import sys
import re
import subprocess
import unicodedata
import concurrent.futures
import requests
from difflib import SequenceMatcher

PLAYLIST_FILE = "playlist.m3u"
SOURCES_FILE = "sources.txt"
EDITS_FILE = "edits.txt"
TIMEOUT_SEC = 8
MAX_WORKERS = 20

# Linkləri heç vaxt avtomatik dəyişməyəcək qruplar (kiçik hərflərlə)
LOCKED_GROUPS = {"россия"}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}

COUNTRY_ALIASES = {
    "TR": ["tr", "turkey", "turkiye", "turk"],
    "RU": ["ru", "russia", "rusiya", "rus"],
    "AZ": ["az", "azerbaijan", "azerbaycan", "azeri"],
    "US": ["us", "usa", "united states", "america"],
    "UK": ["uk", "gb", "united kingdom", "england"],
    "DE": ["de", "germany", "almaniya", "deutschland"],
    "UA": ["ua", "ukraine", "ukrayna"],
}


def fold_text(text: str) -> str:
    text = text.replace("İ", "i").replace("I", "i").replace("ı", "i")
    text = text.replace("Ə", "e").replace("ə", "e")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return text.lower()


def detect_country(extinf: str, name: str, default_country: str = "GENERAL") -> str:
    m = re.search(r'tvg-country="([^"]+)"', extinf, re.IGNORECASE)
    if m:
        val = fold_text(m.group(1).strip())
        for code, aliases in COUNTRY_ALIASES.items():
            if val in aliases or val.upper() == code:
                return code
        return val.upper()

    group_m = re.search(r'group-title="([^"]+)"', extinf, re.IGNORECASE)
    text = fold_text(f"{group_m.group(1) if group_m else ''} {name}")

    pref = re.match(r'^[\[\(]?([a-z]{2})[\]\)\s:|/-]', text.strip())
    if pref:
        code = pref.group(1).upper()
        if code in COUNTRY_ALIASES:
            return code

    for code, aliases in COUNTRY_ALIASES.items():
        for alias in aliases:
            if re.search(rf'\b{re.escape(alias)}\b', text):
                return code

    return default_country


def detect_country_from_url(url: str) -> str:
    lower = url.lower()
    for code in COUNTRY_ALIASES:
        if re.search(rf'(^|[/_-]){code.lower()}([/_-]|\.m3u)', lower):
            return code
    return "GENERAL"


def detect_quality(extinf: str, name: str) -> str:
    text = fold_text(f"{extinf} {name}").upper()
    if re.search(r'\b(4K|UHD|2160P?)\b', text):
        return "4K"
    if re.search(r'\b(FHD|1080P?|FULL\s*HD|HD|720P?)\b', text):
        return "HD"
    if re.search(r'\b(SD|480P?|360P?|LQ)\b', text):
        return "SD"
    return "ANY"


def normalize_name(name: str) -> str:
    clean = fold_text(name)
    clean = re.sub(r'^[\[\(]?[a-z]{2}[\]\)\s:|/-]+', '', clean)
    clean = re.sub(r'\b(4k|uhd|fhd|full\s*hd|hd|sd|1080p?|720p?|480p?)\b', '', clean)
    clean = re.sub(r'[^a-z0-9а-яё]', '', clean)
    return clean.strip()


def parse_m3u(content: str, default_country: str = "GENERAL"):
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
            extinf_line = next((m for m in current_meta if m.strip().startswith("#EXTINF")), "")
            name = extinf_line.split(",")[-1].strip() if "," in extinf_line else "Unknown"
            group_m = re.search(r'group-title="([^"]+)"', extinf_line, re.IGNORECASE)
            group_name = fold_text(group_m.group(1).strip()) if group_m else ""
            locked = (
                any("#LOCKED" in m.upper() or "# LOCKED" in m.upper() for m in current_meta)
                or any(g in group_name for g in LOCKED_GROUPS)
            )
            channels.append({
                "meta": current_meta,
                "url": stripped,
                "name": name,
                "country": detect_country(extinf_line, name, default_country),
                "quality": detect_quality(extinf_line, name),
                "norm_name": normalize_name(name),
                "locked": locked,
            })
            current_meta = []

    return header, channels


def set_extinf_attr(extinf_line: str, attr: str, value: str) -> str:
    pattern = rf'{attr}="[^"]*"'
    if re.search(pattern, extinf_line, re.IGNORECASE):
        return re.sub(pattern, f'{attr}="{value}"', extinf_line, flags=re.IGNORECASE)
    if "," in extinf_line:
        head, tail = extinf_line.rsplit(",", 1)
        return f'{head} {attr}="{value}",{tail}'
    return f'{extinf_line} {attr}="{value}"'


def set_extinf_name(extinf_line: str, new_name: str) -> str:
    if "," in extinf_line:
        head, _ = extinf_line.rsplit(",", 1)
        return f"{head},{new_name}"
    return f"{extinf_line},{new_name}"


def is_stream_working(url: str) -> bool:
    if not url.startswith(("http://", "https://")) or "placeholder" in url:
        return False

    try:
        r = requests.get(url, headers=HEADERS, stream=True, timeout=5, allow_redirects=True)
        if r.status_code >= 400:
            r.close()
            return False
        r.close()
    except Exception:
        return False

    cmd = [
        "ffprobe", "-v", "error", "-user_agent", HEADERS["User-Agent"],
        "-show_entries", "stream=codec_type", "-of", "default=noprint_wrappers=1", "-i", url
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=TIMEOUT_SEC)
        output = res.stdout.decode("utf-8", errors="ignore")
        return "codec_type=video" in output or "codec_type=audio" in output
    except Exception:
        return False


def fetch_alternative_channels():
    """Həm sources.txt-dəki onlayn linkləri, həm də GitHub-a yüklənmiş hazır M3U fayllarını oxuyur."""
    alt_channels = []
    try:
        with open(SOURCES_FILE, "r", encoding="utf-8") as f:
            source_items = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
    except FileNotFoundError:
        return []

    for item in source_items:
        try:
            if item.startswith(("http://", "https://")):
                resp = requests.get(item, headers=HEADERS, timeout=15)
                if resp.status_code == 200:
                    def_country = detect_country_from_url(item)
                    _, parsed = parse_m3u(resp.text, default_country=def_country)
                    alt_channels.extend(parsed)
                    print(f"Onlayn mənbə oxundu: {item} ({len(parsed)} kanal)")
            else:
                with open(item, "r", encoding="utf-8") as local_f:
                    def_country = detect_country_from_url(item)
                    _, parsed = parse_m3u(local_f.read(), default_country=def_country)
                    alt_channels.extend(parsed)
                    print(f"Yüklənmiş fayl oxundu: {item} ({len(parsed)} kanal)")
        except Exception as e:
            print(f"Mənbə xətası ({item}): {e}")

    return alt_channels


def find_replacement(target, alt_channels, used_urls):
    candidates = []
    for alt in alt_channels:
        if alt["url"] in used_urls:
            continue
        if target["country"] != "GENERAL" and alt["country"] != target["country"]:
            continue
        if target["quality"] != "ANY" and alt["quality"] != "ANY" and target["quality"] != alt["quality"]:
            continue

        score = 1.0 if target["norm_name"] == alt["norm_name"] else SequenceMatcher(None, target["norm_name"], alt["norm_name"]).ratio()
        if score >= 0.85:
            candidates.append((score, alt))

    candidates.sort(key=lambda x: x[0], reverse=True)
    for _, cand in candidates[:10]:
        if is_stream_working(cand["url"]):
            return cand["url"]
    return None


def match_channel(ch, scope: str, name_pattern: str) -> bool:
    """Kanalın qrup/ölkə və qismən ad şablonuna (* ilə) uyğunluğunu yoxlayır."""
    scope_up = scope.strip().upper()
    if scope_up.startswith("QRUP:"):
        target_group = fold_text(scope.split(":", 1)[1].strip())
        group_m = re.search(r'group-title="([^"]+)"', " ".join(ch["meta"]), re.IGNORECASE)
        ch_group = fold_text(group_m.group(1).strip()) if group_m else ""
        if target_group not in ch_group:
            return False
    elif scope_up not in ("ALL", "ANY", "*"):
        if ch["country"] != scope_up:
            return False

    pat = fold_text(name_pattern.strip())
    ch_name_folded = fold_text(ch["name"])

    if pat == "*":
        return True
    if "*" in pat:
        regex_pat = "^" + ".*".join(re.escape(part) for part in pat.split("*")) + "$"
        return bool(re.match(regex_pat, ch_name_folded))
    return ch["norm_name"] == normalize_name(name_pattern) or ch_name_folded == pat


def apply_manual_edits(my_channels):
    """edits.txt faylındakı bütün əmrləri icra edir."""
    try:
        with open(EDITS_FILE, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return my_channels

    new_edit_lines = []
    alt_channels = None
    used_urls = {ch["url"] for ch in my_channels}
    to_delete = set()

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            new_edit_lines.append(line)
            continue

        parts = [p.strip() for p in stripped.split("|")]
        if len(parts) < 3:
            new_edit_lines.append(line)
            continue

        scope_req, name_pat, action = parts[0], parts[1], fold_text(parts[2])
        value = parts[3] if len(parts) > 3 else ""

        # 1. Yeni qrup yaradıb tək kanal əlavə etmək
        if action == "elave" and value:
            target_group = scope_req.split(":", 1)[1].strip() if scope_req.upper().startswith("QRUP:") else scope_req.strip()
            logo_val = parts[4] if len(parts) > 4 else ""
            extinf_line = f'#EXTINF:-1 tvg-logo="{logo_val}" group-title="{target_group}",{name_pat}'
            my_channels.append({
                "meta": [extinf_line],
                "url": value,
                "name": name_pat,
                "country": detect_country(extinf_line, name_pat),
                "quality": detect_quality(extinf_line, name_pat),
                "norm_name": normalize_name(name_pat),
                "locked": any(g in fold_text(target_group) for g in LOCKED_GROUPS),
            })
            used_urls.add(value)
            new_edit_lines.append(f"# [İCRA EDİLDİ (1 kanal əlavə olundu)] {stripped}")
            continue

        # 2. Hazır M3U linkindən yeni qrup yükləmək (yalnız işlək kanallar)
        if action == "qrup_elave" and value.startswith(("http://", "https://")):
            target_group = scope_req.split(":", 1)[1].strip() if scope_req.upper().startswith("QRUP:") else scope_req.strip()
            try:
                resp = requests.get(value, headers=HEADERS, timeout=15)
                added_count = 0
                if resp.status_code == 200:
                    _, imported = parse_m3u(resp.text, default_country=detect_country_from_url(value))
                    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                        statuses = list(executor.map(lambda c: is_stream_working(c["url"]), imported))
                    for imp_ch, ok in zip(imported, statuses):
                        if not ok or imp_ch["url"] in used_urls:
                            continue
                        ext_idx = next((i for i, m in enumerate(imp_ch["meta"]) if m.strip().startswith("#EXTINF")), None)
                        if ext_idx is not None:
                            imp_ch["meta"][ext_idx] = set_extinf_attr(imp_ch["meta"][ext_idx], "group-title", target_group)
                        else:
                            imp_ch["meta"].append(f'#EXTINF:-1 group-title="{target_group}",{imp_ch["name"]}')
                        my_channels.append(imp_ch)
                        used_urls.add(imp_ch["url"])
                        added_count += 1
                status = f"İCRA EDİLDİ ({added_count} işlək kanal əlavə olundu)" if added_count > 0 else "İŞLƏK KANAL TAPILMADI"
            except Exception as e:
                status = f"XƏTA ({e})"
            new_edit_lines.append(f"# [{status}] {stripped}")
            continue

        # 3. Ardıcıllıqla link və ya loqo yeniləmək
        if action in ("url_sira", "logo_sira"):
            names = [n.strip() for n in name_pat.split(",") if n.strip()]
            values = [v.strip() for v in value.split(",") if v.strip()]
            matched_count = 0
            for n, v in zip(names, values):
                pat_to_use = n if "*" in n else f"*{n}*"
                for ch in my_channels:
                    if match_channel(ch, scope_req, pat_to_use):
                        ext_idx = next((i for i, m in enumerate(ch["meta"]) if m.strip().startswith("#EXTINF")), None)
                        if action == "url_sira":
                            ch["url"] = v
                        elif action == "logo_sira" and ext_idx is not None:
                            ch["meta"][ext_idx] = set_extinf_attr(ch["meta"][ext_idx], "tvg-logo", v)
                        matched_count += 1
                        break
            status = f"İCRA EDİLDİ ({matched_count} kanal)" if matched_count > 0 else "KANAL TAPILMADI"
            new_edit_lines.append(f"# [{status}] {stripped}")
            continue

        # 4. Standart tək və ya qrup üzrə əməliyyatlar
        matched_count = 0
        for idx, ch in enumerate(my_channels):
            if not match_channel(ch, scope_req, name_pat):
                continue

            matched_count += 1
            ext_idx = next((i for i, m in enumerate(ch["meta"]) if m.strip().startswith("#EXTINF")), None)

            if action == "logo" and ext_idx is not None and value:
                ch["meta"][ext_idx] = set_extinf_attr(ch["meta"][ext_idx], "tvg-logo", value)
            elif action == "qrup" and ext_idx is not None and value:
                ch["meta"][ext_idx] = set_extinf_attr(ch["meta"][ext_idx], "group-title", value)
                ch["country"] = detect_country(ch["meta"][ext_idx], ch["name"])
            elif action == "ad" and ext_idx is not None and value:
                ch["meta"][ext_idx] = set_extinf_name(ch["meta"][ext_idx], value)
                ch["name"] = value
                ch["norm_name"] = normalize_name(value)
            elif action == "ad_evez" and ext_idx is not None and "->" in value:
                old_part, new_part = [v.strip() for v in value.split("->", 1)]
                updated_name = re.sub(re.escape(old_part), new_part, ch["name"], flags=re.IGNORECASE)
                ch["meta"][ext_idx] = set_extinf_name(ch["meta"][ext_idx], updated_name)
                ch["name"] = updated_name
                ch["norm_name"] = normalize_name(updated_name)
            elif action == "url" and value:
                ch["url"] = value
            elif action == "kilidle":
                if not ch["locked"]:
                    ch["meta"].insert(0, "#LOCKED")
                    ch["locked"] = True
            elif action == "sil":
                to_delete.add(idx)
            elif action == "yenile":
                if alt_channels is None:
                    alt_channels = fetch_alternative_channels()
                new_url = find_replacement(ch, alt_channels, used_urls - {ch["url"]})
                if new_url:
                    ch["url"] = new_url
                    used_urls.add(new_url)

        status = f"İCRA EDİLDİ ({matched_count} kanal)" if matched_count > 0 else "KANAL TAPILMADI"
        new_edit_lines.append(f"# [{status}] {stripped}")
        print(f"[{status}] {stripped}")

    with open(EDITS_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(new_edit_lines) + "\n")

    return [ch for i, ch in enumerate(my_channels) if i not in to_delete]


def save_playlist(header, channels):
    with open(PLAYLIST_FILE, "w", encoding="utf-8") as f:
        f.write(f"{header}\n")
        for ch in channels:
            for meta_line in ch["meta"]:
                f.write(f"{meta_line}\n")
            f.write(f"{ch['url']}\n\n")


def main():
    edits_only = "--edits-only" in sys.argv

    with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
        header, my_channels = parse_m3u(f.read())

    my_channels = apply_manual_edits(my_channels)

    if edits_only:
        save_playlist(header, my_channels)
        print("Yalnız edits.txt dəyişiklikləri tətbiq olundu.")
        return

    print(f"Ümumi kanal sayı: {len(my_channels)}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        results = list(executor.map(lambda c: True if c["locked"] else is_stream_working(c["url"]), my_channels))

    used_urls = set()
    dead_indices = []

    for idx, (ch, working) in enumerate(zip(my_channels, results)):
        if ch["locked"]:
            used_urls.add(ch["url"])
        elif working and ch["url"] not in used_urls:
            used_urls.add(ch["url"])
        else:
            dead_indices.append(idx)

    print(f"İşlək: {len(my_channels) - len(dead_indices)} | Yenilənməli: {len(dead_indices)}")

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
                print(f"[TAPILMADI] {ch['country']} | {ch['name']}")
                used_urls.add(ch["url"])

    save_playlist(header, my_channels)


if __name__ == "__main__":
    main()
