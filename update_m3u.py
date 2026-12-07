import re
import subprocess
import concurrent.futures
import requests
from difflib import SequenceMatcher

PLAYLIST_FILE = "playlist.m3u"
SOURCES_FILE = "sources.txt"
TIMEOUT_SEC = 8
MAX_WORKERS = 15

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

COUNTRY_ALIASES = {
    "TR": ["tr", "turkey", "türkiyə", "turkiye", "turk"],
    "RU": ["ru", "russia", "rusiya", "rus"],
    "AZ": ["az", "azerbaijan", "azərbaycan", "azerbaycan"],
    "US": ["us", "usa", "united states", "america"],
    "UK": ["uk", "gb", "united kingdom", "england"],
    "DE": ["de", "germany", "almaniya", "deutschland"],
    "UA": ["ua", "ukraine", "ukrayna"],
}


def detect_country(extinf: str, name: str) -> str:
    """Kanalın ölkə kodunu (TR, RU, AZ və s.) müəyyən edir."""
    # 1. tvg-country atributundan yoxla
    m = re.search(r'tvg-country="([^"]+)"', extinf, re.IGNORECASE)
    if m:
        val = m.group(1).strip().upper()
        for code, aliases in COUNTRY_ALIASES.items():
            if val.lower() in aliases or val == code:
                return code
        return val

    # 2. group-title və kanal adından yoxla
    group_m = re.search(r'group-title="([^"]+)"', extinf, re.IGNORECASE)
    text = f"{group_m.group(1) if group_m else ''} {name}".lower()

    # Prefiksləri yoxla (məs: "TR:", "TR |", "[RU]")
    pref = re.match(r'^[\[\(]?([a-z]{2})[\]\)\s:|/-]', text.strip())
    if pref:
        code = pref.group(1).upper()
        if code in COUNTRY_ALIASES:
            return code

    for code, aliases in COUNTRY_ALIASES.items():
        for alias in aliases:
            if re.search(rf'\b{re.escape(alias)}\b', text):
                return code

    return "GENERAL"


def detect_quality(extinf: str, name: str) -> str:
    """Kanalın keyfiyyətini (4K, FHD, HD, SD) ayırd edir."""
    text = f"{extinf} {name}".upper()
    if re.search(r'\b(4K|UHD|2160P?)\b', text):
        return "4K"
    if re.search(r'\b(FHD|1080P?|FULL\s*HD)\b', text):
        return "HD"  # FHD və HD uyğun sayıla bilər
    if re.search(r'\b(HD|720P?)\b', text):
        return "HD"
    if re.search(r'\b(SD|480P?|360P?|LQ)\b', text):
        return "SD"
    return "ANY"


def normalize_name(name: str) -> str:
    """Müqayisə üçün kanal adından ölkə, keyfiyyət və artıq işarələri təmizləyir."""
    clean = name.lower()
    # Ölkə prefikslərini sil
    clean = re.sub(r'^[\[\(]?[a-z]{2}[\]\)\s:|/-]+', '', clean)
    # Keyfiyyət sözlərini sil
    clean = re.sub(r'\b(4k|uhd|fhd|full\s*hd|hd|sd|1080p?|720p?|480p?|tv)\b', '', clean)
    # Yalnız hərf və rəqəmləri saxla
    clean = re.sub(r'[^a-z0-9а-яёəğüöıçş]', '', clean)
    return clean.strip()


def parse_m3u(content: str):
    """M3U mətnini strukturlaşdırılmış siyahıya çevirir (əl ilə edilən etiketləri qoruyur)."""
    lines = content.splitlines()
    header = "#EXTM3U"
    channels = []
    current_meta = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#EXTM3U"):
            header = stripped
            continue
        if stripped.startswith("#"):
            current_meta.append(line)
        else:
            # Bu sətir yayım URL-idir
            extinf_line = next((m for m in current_meta if m.strip().startswith("#EXTINF")), "")
            name = extinf_line.split(",")[-1].strip() if "," in extinf_line else "Unknown"
            channels.append({
                "meta": current_meta,  # #EXTINF, #EXTVLCOPT və s. hamısını qoruyur
                "url": stripped,
                "name": name,
                "country": detect_country(extinf_line, name),
                "quality": detect_quality(extinf_line, name),
                "norm_name": normalize_name(name),
            })
            current_meta = []

    return header, channels


def is_stream_working(url: str) -> bool:
    """Linkin həqiqətən işlək olub-olmadığını ffprobe ilə yoxlayır."""
    if not url.startswith(("http://", "https://")) or "placeholder" in url:
        return False

    try:
        # Əvvəlcə sürətli HTTP HEAD/GET yoxlaması
        r = requests.get(url, headers=HEADERS, stream=True, timeout=5, allow_redirects=True)
        if r.status_code >= 400:
            r.close()
            return False
        r.close()
    except Exception:
        return False

    # Real video/audio axını gəldiyini ffprobe ilə təsdiqlə
    cmd = [
        "ffprobe",
        "-v", "error",
        "-user_agent", HEADERS["User-Agent"],
        "-show_entries", "stream=codec_type",
        "-of", "default=noprint_wrappers=1",
        "-i", url
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT_SEC)
        output = res.stdout.decode("utf-8", errors="ignore")
        return "codec_type=video" in output or "codec_type=audio" in output
    except Exception:
        return False


def fetch_alternative_channels():
    """sources.txt faylındakı alternativ M3U linklərindən kanalları çəkir."""
    alt_channels = []
    try:
        with open(SOURCES_FILE, "r", encoding="utf-8") as f:
            source_urls = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
    except FileNotFoundError:
        print("sources.txt tapılmadı.")
        return []

    for s_url in source_urls:
        try:
            resp = requests.get(s_url, headers=HEADERS, timeout=15)
            if resp.status_code == 200:
                _, parsed = parse_m3u(resp.text)
                alt_channels.extend(parsed)
                print(f"Mənbə oxundu: {s_url} ({len(parsed)} kanal)")
        except Exception as e:
            print(f"Mənbə xətası ({s_url}): {e}")

    return alt_channels


def find_replacement(target, alt_channels, used_urls):
    """Ölkə, keyfiyyət və ada görə təkrarlanmayan və işlək alternativ link tapır."""
    candidates = []
    for alt in alt_channels:
        if alt["url"] in used_urls:
            continue

        # Ölkə uyğunluğu (hər ikisi məlumdursa, mütləq eyni olmalıdır)
        if target["country"] != "GENERAL" and alt["country"] != "GENERAL":
            if target["country"] != alt["country"]:
                continue

        # Keyfiyyət uyğunluğu (HD və SD qarışmasın)
        if target["quality"] != "ANY" and alt["quality"] != "ANY":
            if target["quality"] != alt["quality"]:
                continue

        # Ad oxşarlığı
        if target["norm_name"] == alt["norm_name"]:
            score = 1.0
        else:
            score = SequenceMatcher(None, target["norm_name"], alt["norm_name"]).ratio()

        if score >= 0.85:
            candidates.append((score, alt))

    # Ən yüksək uyğunluğa görə sırala və yalnız işlək olanı seç
    candidates.sort(key=lambda x: x[0], reverse=True)
    for _, cand in candidates[:10]:  # Ən yaxşı 10 namizədi yoxla
        if is_stream_working(cand["url"]):
            return cand["url"]

    return None


def main():
    with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
        header, my_channels = parse_m3u(f.read())

    print(f"Ümumi kanal sayı: {len(my_channels)}")

    # 1. Mövcud kanalları paralel şəkildə yoxla
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        results = list(executor.map(lambda c: is_stream_working(c["url"]), my_channels))

    used_urls = set()
    dead_indices = []

    for idx, (ch, working) in enumerate(zip(my_channels, results)):
        if working and ch["url"] not in used_urls:
            used_urls.add(ch["url"])
        elif not working:
            dead_indices.append(idx)
        else:
            # Eyni link iki kanalda təkrarlanıbsa, ikincisini yenilənməyə göndər
            dead_indices.append(idx)

    print(f"İşlək: {len(my_channels) - len(dead_indices)} | Yenilənməli: {len(dead_indices)}")

    # 2. Yalnız dayanmış kanallar varsa, alternativ mənbələri çək
    if dead_indices:
        alt_channels = fetch_alternative_channels()
        for idx in dead_indices:
            ch = my_channels[idx]
            new_url = find_replacement(ch, alt_channels, used_urls)
            if new_url:
                print(f"[YENİLƏNDİ] {ch['country']} | {ch['name']} -> {new_url}")
                ch["url"] = new_url
                used_urls.add(new_url)
            else:
                print(f"[TAPILMADI] {ch['country']} | {ch['name']} (köhnə link saxlanıldı)")

    # 3. Yenilənmiş playlist.m3u faylını yaz
    with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
        f.write(f"{header}\n")
        for ch in my_channels:
            for meta_line in ch["meta"]:
                f.write(f"{meta_line}\n")
            f.write(f"{ch['url']}\n\n")


if __name__ == "__main__":
    main()
