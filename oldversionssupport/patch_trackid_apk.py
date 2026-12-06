#!/usr/bin/env python3
"""
Patcher for apktool-extracted Sony TrackID APK.
- Replaces hardcoded Sony server URLs in ServerApiManager.smali
- Fixes AudioSource.isAudioSourceAvailable() so Android 10+ does not fail with "Microphone is busy"
- Adds a fallback country code ("US") in ConfigManager.getCountryCode() and CountryDetails.getCountryApiHref()
  to prevent NullPointerException in NowTracked.fetch() on Scan and FluxApi infinite loading
- Redirects audio recognition (IdentificationThread + GracenoteQuery + GracenoteResponse)
  from Gracenote GNSDK to the replacement server's /recognize endpoint (AcoustID)
- Optionally bypasses PinningCertTrustManager SSL pinning in TrackIdNetwork.smali
- Optionally enables android:usesCleartextTraffic="true" in AndroidManifest.xml

Usage:
    python3 patch_trackid_apk.py /path/to/extracted_folder --url http://192.168.1.50:8080/meta/v0.8/
    python3 patch_trackid_apk.py /path/to/extracted_folder --url https://trackid.example.com/meta/v0.8/ --bypass-ssl-pinning
"""

import argparse
import re
import shutil
import sys
from pathlib import Path

SONY_URLS = [
    "https://acr.sonymobile.com/meta/v0.8/",
    "https://acr-stage.sonymobile.com/meta/v0.8/",
    "https://acr-dev.sonymobile.com/meta/v0.8/",
    "https://acr.sonymobile.com/v0.7/",
    "https://acr-stage.sonymobile.com/v0.7/",
    "https://meta-dev.acr-origin.sonymobile.com/meta/v0.8/",
    "http://meta-dev.acr-origin.sonymobile.com/meta/v0.8/",
    "https://meta-stage.acr-origin.sonymobile.com/meta/v0.8/",
    "http://meta-stage.acr-origin.sonymobile.com/meta/v0.8/",
    "http://eol-dev.acr-origin.sonymobile.com/meta/v0.8/",
]


def find_smali(apk_dir: Path, rel_path: str) -> Path | None:
    """Locate a smali file across smali/, smali_classes2/, smali_classes3/, etc."""
    for d in sorted(apk_dir.glob("smali*")):
        if d.is_dir():
            cand = d / rel_path
            if cand.exists():
                return cand
    return None


def backup_file(path: Path) -> None:
    bak = path.with_suffix(path.suffix + ".bak")
    if not bak.exists():
        shutil.copy2(path, bak)


def patch_server_api_manager(apk_dir: Path, new_url: str, dry_run: bool) -> int:
    target = find_smali(apk_dir, "com/sonymobile/trackidcommon/util/ServerApiManager.smali")
    if target is None:
        props = apk_dir / "unknown/resource-common.properties"
        if props.exists():
            return patch_trackid3_properties(props, new_url, dry_run)
        raise FileNotFoundError("Missing ServerApiManager.smali and unknown/resource-common.properties")

    text = target.read_text(encoding="utf-8")
    replacements = 0
    for old_url in SONY_URLS:
        count = text.count(old_url)
        if count:
            text = text.replace(old_url, new_url)
            replacements += count

    if replacements == 0:
        print("[WARN] No original Sony URLs found in ServerApiManager.smali (already patched?)")
    else:
        print(f"[OK] Replaced {replacements} URL occurrence(s) in ServerApiManager.smali -> {new_url}")
        if not dry_run:
            backup_file(target)
            target.write_text(text, encoding="utf-8")
    return replacements



def _derive_trackid3_urls(new_url: str) -> tuple[str, str]:
    base_root = re.sub(r"/(?:meta/)?v\d+\.\d+/?$", "", new_url.rstrip("/"))
    return f"{base_root}/trackid3/mobile/", f"{base_root}/trackid3/clientversion/1.0/version"


def patch_trackid3_properties(props_path: Path, new_url: str, dry_run: bool) -> int:
    t3_mobile, t3_ver = _derive_trackid3_urls(new_url)
    text = props_path.read_text(encoding="utf-8", errors="ignore")
    replacements = 0
    for key, val in [
        ("ServerURL", t3_mobile),
        ("ChinaServerURL", t3_mobile),
        ("CheckForUpdateURL", t3_ver),
        ("HttpsVerifyCertificate", "false"),
        ("HttpsVerifyServerHostname", "false"),
    ]:
        new_text, n = re.subn(rf"(?m)^{re.escape(key)}=.*$", f"{key}={val}", text)
        if n and new_text != text:
            text = new_text
            replacements += n
    if replacements == 0:
        print("[WARN] No TrackID 3.x properties updated in resource-common.properties (already patched?)")
    else:
        print(f"[OK] Updated {replacements} setting(s) in unknown/resource-common.properties -> {t3_mobile}")
        if not dry_run:
            backup_file(props_path)
            props_path.write_text(text, encoding="utf-8")
    return replacements


def patch_audio_source_check(apk_dir: Path, dry_run: bool) -> bool:
    """
    On Android 10+, isAudioSourceAvailable() tries to start a MediaRecorder writing
    to /dev/null, which fails under modern SELinux/storage restrictions and makes
    TrackID report 'Another application is using the microphone'.
    Patching it to return true lets AudioRecord open normally (supports 4.6 AudioSource
    and 4.0/4.3 Utils).
    """
    target = find_smali(apk_dir, "com/sonyericsson/trackid/tracking/audiosource/AudioSource.smali")
    method_regex = r"(\.method (?:private|public static) isAudioSourceAvailable\(I\)Z\n).*?(\.end method)"
    if target is None:
        target = find_smali(apk_dir, "com/sonymobile/acr/sdk/util/Utils.smali")
    if target is None:
        cand_381 = find_smali(apk_dir, "com/sonyericsson/trackid/model/android/d/h/a.smali")
        if cand_381 is not None and "/dev/null" in cand_381.read_text(encoding="utf-8"):
            target = cand_381
            method_regex = r"(\.method private static a\(I\)Z\n).*?(\.end method)"
    if target is None:
        print("[INFO] No isAudioSourceAvailable() class found (3.x APK); skipping mic check patch.")
        return False

    text = target.read_text(encoding="utf-8")
    pattern = re.compile(method_regex, re.DOTALL)
    if not pattern.search(text):
        print(f"[WARN] Could not locate isAudioSourceAvailable(I)Z in {target.name}.")
        return False

    replacement = (
        r"\1"
        "    .locals 1\n\n"
        "    const/4 v0, 0x1\n\n"
        "    return v0\n"
        r"\2"
    )
    new_text = pattern.sub(replacement, text, count=1)
    if new_text == text:
        print(f"[INFO] {target.name} isAudioSourceAvailable() already patched.")
        return False

    print(f"[OK] Patched {target.name}.isAudioSourceAvailable() for Android 10+ compatibility.")
    if not dry_run:
        backup_file(target)
        target.write_text(new_text, encoding="utf-8")
    return True


def patch_config_manager_country_code(apk_dir: Path, dry_run: bool) -> bool:
    """
    ConfigManager.getCountryCode() returns null when 'country-code' is unset in Settings.
    Patching getCountryCode() to fall back to "US" when TextUtils.isEmpty(v0) prevents
    NullPointerExceptions across v4.0/v4.3/v4.6.
    """
    target = find_smali(apk_dir, "com/sonymobile/trackidcommon/ConfigManager.smali")
    if target is None:
        print("[INFO] ConfigManager.smali not found (3.x APK); skipping country patch.")
        return False

    text = target.read_text(encoding="utf-8")
    m = re.search(
        r"(\.method public (?:static )?getCountryCode\(\)Ljava/lang/String;\n.*?)(\n\s*(?::cond_0\s*\n\s*)?return-object v0\s*\n\.end method)",
        text,
        re.DOTALL,
    )
    if not m:
        print("[WARN] Could not locate ConfigManager.getCountryCode() in expected form.")
        return False
    if 'const-string v0, "US"' in m.group(0):
        print("[INFO] ConfigManager.getCountryCode() already patched.")
        return False

    tail = m.group(2)
    if ":cond_0" not in tail:
        tail = "\n    :cond_0" + tail
    injected = (
        m.group(1)
        + "\n    invoke-static {v0}, Landroid/text/TextUtils;->isEmpty(Ljava/lang/CharSequence;)Z\n\n"
        "    move-result v1\n\n"
        "    if-eqz v1, :cond_0\n\n"
        "    const-string v0, \"US\"\n"
        + tail
    )
    new_text = text[: m.start()] + injected + text[m.end() :]
    print("[OK] Patched ConfigManager.getCountryCode() with 'US' fallback.")
    if not dry_run:
        backup_file(target)
        target.write_text(new_text, encoding="utf-8")
    return True


def patch_country_code_fallback(apk_dir: Path, dry_run: bool) -> bool:
    changed = patch_config_manager_country_code(apk_dir, dry_run)

    target = find_smali(apk_dir, "com/sonyericsson/trackid/model/CountryDetails.smali")
    if target is None:
        return changed

    text = target.read_text(encoding="utf-8")
    anchor = "    if-nez v5, :cond_0\n"
    if anchor not in text:
        return changed

    replacement = (
        "    if-eqz v5, :cond_patched_cc\n\n"
        "    const-string v0, \"US\"\n\n"
        "    :cond_patched_cc\n"
        "    if-nez v5, :cond_patched_go\n\n"
        "    :cond_patched_go\n"
    )
    new_text = text.replace(anchor, replacement, 1)
    print("[OK] Patched CountryDetails.getCountryApiHref() with 'US' fallback for empty country code.")
    if not dry_run:
        backup_file(target)
        target.write_text(new_text, encoding="utf-8")
    return True



REVIVAL_HTTP_SMALI = """.class public Lcom/sonymobile/trackidcommon/util/TrackIdRevivalHttp;
.super Ljava/lang/Object;

.method public static recognize(Ljava/lang/String;[BI)[Ljava/lang/String;
    .locals 7

    const/4 v0, 0x0

    if-eqz p1, :cond_ret
    array-length v1, p1
    if-lez v1, :cond_ret

    :try_start_0
    new-instance v1, Ljava/net/URL;
    invoke-direct {v1, p0}, Ljava/net/URL;-><init>(Ljava/lang/String;)V

    invoke-virtual {v1}, Ljava/net/URL;->openConnection()Ljava/net/URLConnection;
    move-result-object v1
    check-cast v1, Ljava/net/HttpURLConnection;

    const-string v2, "POST"
    invoke-virtual {v1, v2}, Ljava/net/HttpURLConnection;->setRequestMethod(Ljava/lang/String;)V

    const/4 v2, 0x1
    invoke-virtual {v1, v2}, Ljava/net/HttpURLConnection;->setDoOutput(Z)V

    const/16 v2, 0x3a98
    invoke-virtual {v1, v2}, Ljava/net/HttpURLConnection;->setConnectTimeout(I)V
    const/16 v2, 0x4e20
    invoke-virtual {v1, v2}, Ljava/net/HttpURLConnection;->setReadTimeout(I)V

    const-string v2, "Content-Type"
    const-string v3, "text/plain; charset=utf-8"
    invoke-virtual {v1, v2, v3}, Ljava/net/HttpURLConnection;->setRequestProperty(Ljava/lang/String;Ljava/lang/String;)V

    const/4 v2, 0x2
    invoke-static {p1, v2}, Landroid/util/Base64;->encodeToString([BI)Ljava/lang/String;
    move-result-object v2

    new-instance v3, Ljava/lang/StringBuilder;
    const-string v4, "PCM:"
    invoke-direct {v3, v4}, Ljava/lang/StringBuilder;-><init>(Ljava/lang/String;)V
    invoke-virtual {v3, p2}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;
    const-string v4, ":"
    invoke-virtual {v3, v4}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;
    invoke-virtual {v3, v2}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;
    invoke-virtual {v3}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;
    move-result-object v2

    const-string v3, "UTF-8"
    invoke-virtual {v2, v3}, Ljava/lang/String;->getBytes(Ljava/lang/String;)[B
    move-result-object v2

    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->getOutputStream()Ljava/io/OutputStream;
    move-result-object v3
    invoke-virtual {v3, v2}, Ljava/io/OutputStream;->write([B)V
    invoke-virtual {v3}, Ljava/io/OutputStream;->close()V

    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->getResponseCode()I
    move-result v2
    const/16 v3, 0xc8
    if-ne v2, v3, :cond_disc

    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->getInputStream()Ljava/io/InputStream;
    move-result-object v2

    new-instance v3, Ljava/io/ByteArrayOutputStream;
    invoke-direct {v3}, Ljava/io/ByteArrayOutputStream;-><init>()V
    const/16 v4, 0x400
    new-array v4, v4, [B

    :goto_read
    invoke-virtual {v2, v4}, Ljava/io/InputStream;->read([B)I
    move-result v5
    const/4 v6, -0x1
    if-eq v5, v6, :cond_done
    const/4 v6, 0x0
    invoke-virtual {v3, v4, v6, v5}, Ljava/io/ByteArrayOutputStream;->write([BII)V
    goto :goto_read

    :cond_done
    invoke-virtual {v2}, Ljava/io/InputStream;->close()V
    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->disconnect()V

    new-instance v2, Ljava/lang/String;
    invoke-virtual {v3}, Ljava/io/ByteArrayOutputStream;->toByteArray()[B
    move-result-object v3
    const-string v4, "UTF-8"
    invoke-direct {v2, v3, v4}, Ljava/lang/String;-><init>([BLjava/lang/String;)V

    new-instance v3, Lorg/json/JSONObject;
    invoke-direct {v3, v2}, Lorg/json/JSONObject;-><init>(Ljava/lang/String;)V

    const/4 v4, 0x6
    new-array v4, v4, [Ljava/lang/String;

    const-string v5, "match"
    invoke-virtual {v3, v5}, Lorg/json/JSONObject;->optBoolean(Ljava/lang/String;)Z
    move-result v5
    if-eqz v5, :cond_nomatch
    const-string v5, "1"
    goto :goto_m
    :cond_nomatch
    const-string v5, "0"
    :goto_m
    const/4 v6, 0x0
    aput-object v5, v4, v6

    const-string v5, "id"
    const-string v6, ""
    invoke-virtual {v3, v5, v6}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;
    move-result-object v5
    const/4 v6, 0x1
    aput-object v5, v4, v6

    const-string v5, "track"
    const-string v6, ""
    invoke-virtual {v3, v5, v6}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;
    move-result-object v5
    const/4 v6, 0x2
    aput-object v5, v4, v6

    const-string v5, "artist"
    const-string v6, ""
    invoke-virtual {v3, v5, v6}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;
    move-result-object v5
    const/4 v6, 0x3
    aput-object v5, v4, v6

    const-string v5, "album"
    const-string v6, ""
    invoke-virtual {v3, v5, v6}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;
    move-result-object v5
    const/4 v6, 0x4
    aput-object v5, v4, v6

    const-string v5, "albumArtist"
    const-string v6, ""
    invoke-virtual {v3, v5, v6}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;
    move-result-object v5
    const/4 v6, 0x5
    aput-object v5, v4, v6

    return-object v4

    :cond_disc
    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->disconnect()V
    :try_end_0
    .catch Ljava/lang/Exception; {:try_start_0 .. :try_end_0} :catch_0

    :cond_ret
    return-object v0

    :catch_0
    move-exception v1
    return-object v0
.end method
"""


def inject_revival_http_helper(apk_dir: Path, dry_run: bool) -> None:
    target = apk_dir / "smali/com/sonymobile/trackidcommon/util/TrackIdRevivalHttp.smali"
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(REVIVAL_HTTP_SMALI, encoding="utf-8")


def patch_43_recognition(apk_dir: Path, recognize_url: str, dry_run: bool) -> bool:
    id_task = find_smali(apk_dir, "com/sonymobile/acr/sdk/MusicRecognitionEntourageSdk$IdentificationTask.smali")
    if id_task is None:
        return False
    text = id_task.read_text(encoding="utf-8")
    if "Lcom/sonymobile/acr/sdk/api/TrackingResult;" not in text:
        return False
    if "TrackIdRevivalHttp;->recognize" in text:
        print("[INFO] 4.3 IdentificationTask already patched.")
        return False
    pattern = re.compile(r"(\.method public run\(\)V\n).*?(\.end method)", re.DOTALL)
    if not pattern.search(text):
        return False
    replacement = (
        r"\1"
        "    .locals 6\n\n"
        "    iget-boolean v0, p0, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk$IdentificationTask;->mCancelled:Z\n\n"
        "    if-eqz v0, :cond_go\n\n"
        "    return-void\n\n"
        "    :cond_go\n"
        "    iget-object v0, p0, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk$IdentificationTask;->this$0:Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;\n\n"
        "    sget-object v4, Lcom/sonymobile/acr/sdk/States;->FINGERPRINTING:Lcom/sonymobile/acr/sdk/States;\n\n"
        "    const/4 v5, 0x1\n\n"
        "    invoke-static {v0, v4, v5}, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;->access$200(Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;Lcom/sonymobile/acr/sdk/States;Z)V\n\n"
        "    invoke-static {v0}, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;->access$700(Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;)Lcom/sonymobile/acr/sdk/api/audiosource/AbstractAudioSource;\n\n"
        "    move-result-object v1\n\n"
        "    invoke-virtual {v1}, Lcom/sonymobile/acr/sdk/api/audiosource/AbstractAudioSource;->getSampleRate()I\n\n"
        "    move-result v1\n\n"
        "    iget-object v2, p0, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk$IdentificationTask;->mAudioBytes:[B\n\n"
        f"    const-string v3, \"{recognize_url}\"\n\n"
        "    invoke-static {v3, v2, v1}, Lcom/sonymobile/trackidcommon/util/TrackIdRevivalHttp;->recognize(Ljava/lang/String;[BI)[Ljava/lang/String;\n\n"
        "    move-result-object v1\n\n"
        "    new-instance v3, Lcom/sonymobile/acr/sdk/api/TrackingResult;\n\n"
        "    invoke-direct {v3}, Lcom/sonymobile/acr/sdk/api/TrackingResult;-><init>()V\n\n"
        "    if-eqz v1, :cond_nomatch\n\n"
        "    const/4 v2, 0x0\n\n"
        "    aget-object v2, v1, v2\n\n"
        "    const-string v4, \"1\"\n\n"
        "    invoke-virtual {v4, v2}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z\n\n"
        "    move-result v2\n\n"
        "    if-eqz v2, :cond_nomatch\n\n"
        "    const/4 v2, 0x1\n\n"
        "    invoke-virtual {v3, v2}, Lcom/sonymobile/acr/sdk/api/TrackingResult;->setIsMatch(Z)V\n\n"
        "    aget-object v4, v1, v2\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonymobile/acr/sdk/api/TrackingResult;->setGracenoteId(Ljava/lang/String;)V\n\n"
        "    const/4 v2, 0x2\n\n"
        "    aget-object v4, v1, v2\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonymobile/acr/sdk/api/TrackingResult;->setTitle(Ljava/lang/String;)V\n\n"
        "    const/4 v2, 0x3\n\n"
        "    aget-object v4, v1, v2\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonymobile/acr/sdk/api/TrackingResult;->setArtist(Ljava/lang/String;)V\n\n"
        "    const/4 v2, 0x4\n\n"
        "    aget-object v4, v1, v2\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonymobile/acr/sdk/api/TrackingResult;->setAlbumName(Ljava/lang/String;)V\n\n"
        "    const/4 v2, 0x5\n\n"
        "    aget-object v4, v1, v2\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonymobile/acr/sdk/api/TrackingResult;->setAlbumArtist(Ljava/lang/String;)V\n\n"
        "    goto :goto_send\n\n"
        "    :cond_nomatch\n"
        "    const/4 v2, 0x0\n\n"
        "    invoke-virtual {v3, v2}, Lcom/sonymobile/acr/sdk/api/TrackingResult;->setIsMatch(Z)V\n\n"
        "    :goto_send\n"
        "    invoke-virtual {v0, v3}, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;->sendResult(Lcom/sonymobile/acr/sdk/api/TrackingResult;)V\n\n"
        "    sget-object v4, Lcom/sonymobile/acr/sdk/States;->RECORDING:Lcom/sonymobile/acr/sdk/States;\n\n"
        "    const/4 v5, 0x1\n\n"
        "    invoke-static {v0, v4, v5}, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;->access$200(Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;Lcom/sonymobile/acr/sdk/States;Z)V\n\n"
        "    return-void\n"
        r"\2"
    )
    new_text = pattern.sub(replacement, text, count=1)
    inject_revival_http_helper(apk_dir, dry_run)
    print(f"[OK] Patched 4.3 MusicRecognitionEntourageSdk$IdentificationTask -> {recognize_url}")
    if not dry_run:
        backup_file(id_task)
        id_task.write_text(new_text, encoding="utf-8")
    return True


def patch_40_recognition(apk_dir: Path, recognize_url: str, dry_run: bool) -> bool:
    id_task = find_smali(apk_dir, "com/sonymobile/acr/sdk/MusicRecognitionEntourageSdk$IdentificationTask.smali")
    sdk_res = find_smali(apk_dir, "com/sonymobile/acr/sdk/SdkResult.smali")
    if id_task is None or sdk_res is None:
        return False
    task_text = id_task.read_text(encoding="utf-8")
    if "TrackIdRevivalHttp;->recognize" in task_text:
        print("[INFO] 4.0 IdentificationTask already patched.")
        return False

    res_text = sdk_res.read_text(encoding="utf-8")
    if "fromTrackIdMatch" not in res_text:
        helper_method = """
.method public static fromTrackIdMatch([Ljava/lang/String;)Lcom/sonymobile/acr/sdk/SdkResult;
    .locals 4

    new-instance v0, Lcom/sonymobile/acr/sdk/SdkResult;
    const/4 v1, 0x0
    check-cast v1, Lcom/gracenote/gnsdk/Metadata/GnResult;
    invoke-direct {v0, v1}, Lcom/sonymobile/acr/sdk/SdkResult;-><init>(Lcom/gracenote/gnsdk/Metadata/GnResult;)V

    sget-object v1, Lcom/sonymobile/acr/sdk/api/IAcrResult$Type;->MUSIC:Lcom/sonymobile/acr/sdk/api/IAcrResult$Type;
    iput-object v1, v0, Lcom/sonymobile/acr/sdk/SdkResult;->mType:Lcom/sonymobile/acr/sdk/api/IAcrResult$Type;

    if-eqz p0, :cond_nomatch
    const/4 v1, 0x0
    aget-object v1, p0, v1
    const-string v2, "1"
    invoke-virtual {v2, v1}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v1
    if-eqz v1, :cond_nomatch

    const/4 v1, 0x1
    iput v1, v0, Lcom/sonymobile/acr/sdk/SdkResult;->mCount:I
    aget-object v2, p0, v1
    iput-object v2, v0, Lcom/sonymobile/acr/sdk/SdkResult;->mId:Ljava/lang/String;
    const/4 v1, 0x2
    aget-object v2, p0, v1
    iput-object v2, v0, Lcom/sonymobile/acr/sdk/SdkResult;->mTitle:Ljava/lang/String;
    const/4 v1, 0x3
    aget-object v2, p0, v1
    iput-object v2, v0, Lcom/sonymobile/acr/sdk/SdkResult;->mArtist:Ljava/lang/String;
    const/4 v1, 0x4
    aget-object v2, p0, v1
    iput-object v2, v0, Lcom/sonymobile/acr/sdk/SdkResult;->mSubtitle:Ljava/lang/String;
    const/4 v1, 0x5
    aget-object v2, p0, v1
    iput-object v2, v0, Lcom/sonymobile/acr/sdk/SdkResult;->mAlbumArtist:Ljava/lang/String;
    return-object v0

    :cond_nomatch
    const/4 v1, 0x0
    iput v1, v0, Lcom/sonymobile/acr/sdk/SdkResult;->mCount:I
    return-object v0
.end method
"""
        res_text = res_text + helper_method

    pattern = re.compile(r"(\.method private executeSearch\(\[B\)V\n).*?(\.end method)", re.DOTALL)
    if not pattern.search(task_text):
        return False
    replacement = (
        r"\1"
        "    .locals 3\n\n"
        "    iget-boolean v0, p0, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk$IdentificationTask;->mCancelled:Z\n\n"
        "    if-eqz v0, :cond_go\n\n"
        "    return-void\n\n"
        "    :cond_go\n"
        "    iget-object v0, p0, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk$IdentificationTask;->this$0:Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;\n\n"
        "    invoke-static {v0}, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;->access$800(Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;)Lcom/sonymobile/acr/sdk/api/audiosource/AbstractAudioSource;\n\n"
        "    move-result-object v1\n\n"
        "    invoke-virtual {v1}, Lcom/sonymobile/acr/sdk/api/audiosource/AbstractAudioSource;->getSampleRate()I\n\n"
        "    move-result v1\n\n"
        f"    const-string v2, \"{recognize_url}\"\n\n"
        "    invoke-static {v2, p1, v1}, Lcom/sonymobile/trackidcommon/util/TrackIdRevivalHttp;->recognize(Ljava/lang/String;[BI)[Ljava/lang/String;\n\n"
        "    move-result-object v1\n\n"
        "    invoke-static {v1}, Lcom/sonymobile/acr/sdk/SdkResult;->fromTrackIdMatch([Ljava/lang/String;)Lcom/sonymobile/acr/sdk/SdkResult;\n\n"
        "    move-result-object v1\n\n"
        "    invoke-virtual {v0, v1}, Lcom/sonymobile/acr/sdk/MusicRecognitionEntourageSdk;->sendResult(Lcom/sonymobile/acr/sdk/IInternalResult;)V\n\n"
        "    return-void\n"
        r"\2"
    )
    new_task_text = pattern.sub(replacement, task_text, count=1)
    inject_revival_http_helper(apk_dir, dry_run)
    print(f"[OK] Patched 4.0 MusicRecognitionEntourageSdk$IdentificationTask + SdkResult -> {recognize_url}")
    if not dry_run:
        backup_file(sdk_res)
        sdk_res.write_text(res_text, encoding="utf-8")
        backup_file(id_task)
        id_task.write_text(new_task_text, encoding="utf-8")
    return True


def patch_381_recognition(apk_dir: Path, recognize_url: str, dry_run: bool) -> bool:
    gn_svc = find_smali(apk_dir, "com/sonyericsson/trackid/model/android/d/h/b/d.smali")
    gn_res = find_smali(apk_dir, "com/gracenote/mmid/MobileSDK/GNSearchResult.smali")
    if gn_svc is None or gn_res is None:
        return False
    svc_text = gn_svc.read_text(encoding="utf-8")
    if "TrackIdRevivalHttp;->recognize" in svc_text or "RevivalTask" in svc_text:
        print("[INFO] 3.81 GNSearchServiceImpl already patched.")
        return False

    res_text = gn_res.read_text(encoding="utf-8")
    cover_base = recognize_url.rsplit("/recognize", 1)[0] + "/assets/cover/"
    if "fromTrackIdMatch" not in res_text:
        res_helper = """
.method public static fromTrackIdMatch([Ljava/lang/String;)Lcom/gracenote/mmid/MobileSDK/GNSearchResult;
    .locals 41

    new-instance v0, Lcom/gracenote/mmid/MobileSDK/GNSearchResult;
    const/4 v1, 0x0
    check-cast v1, Lcom/gracenote/mmid/MobileSDK/GNConfig;
    invoke-direct {v0, v1}, Lcom/gracenote/mmid/MobileSDK/GNSearchResult;-><init>(Lcom/gracenote/mmid/MobileSDK/GNConfig;)V

    if-eqz p0, :cond_nomatch
    const/4 v2, 0x0
    aget-object v2, p0, v2
    const-string v3, "1"
    invoke-virtual {v3, v2}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v2
    if-eqz v2, :cond_nomatch

    const/4 v2, 0x0
    invoke-virtual {v0, v2}, Lcom/gracenote/mmid/MobileSDK/GNSearchResult;->setErrCode(I)V
    invoke-virtual {v0, v2}, Lcom/gracenote/mmid/MobileSDK/GNSearchResult;->setStatusCode(I)V

    const/4 v2, 0x1
    aget-object v14, p0, v2
    const/4 v2, 0x2
    aget-object v13, p0, v2
    const/4 v2, 0x3
    aget-object v10, p0, v2
    const/4 v2, 0x4
    aget-object v5, p0, v2
    const/4 v2, 0x5
    aget-object v7, p0, v2

    new-instance v3, Lcom/gracenote/mmid/MobileSDK/GNSearchResponse;
    const-string v4, "OK"
    const/4 v6, 0x0
    const/4 v8, 0x0
    const/4 v9, 0x0
    const/4 v11, 0x0
    const/4 v12, 0x0
    const/4 v15, 0x0
    new-instance v16, Lcom/gracenote/mmid/MobileSDK/GNCoverArt;
    new-instance v17, Ljava/lang/StringBuilder;
    const-string v18, "__COVER_BASE__"
    invoke-direct/range {v17 .. v18}, Ljava/lang/StringBuilder;-><init>(Ljava/lang/String;)V
    move-object/from16 v18, v14
    invoke-virtual/range {v17 .. v18}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;
    const-string v18, ".png"
    invoke-virtual/range {v17 .. v18}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;
    invoke-virtual/range {v17 .. v17}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;
    move-result-object v17
    invoke-direct/range {v16 .. v17}, Lcom/gracenote/mmid/MobileSDK/GNCoverArt;-><init>(Ljava/lang/String;)V
    const/16 v17, 0x0
    const/16 v18, 0x0
    const/16 v19, 0x0
    const/16 v20, 0x0
    const/16 v21, 0x0
    const/16 v22, 0x0
    const/16 v23, 0x0
    const/16 v24, 0x0
    const/16 v25, 0x0
    const/16 v26, 0x0
    const/16 v27, 0x0
    const/16 v28, 0x0
    const/16 v29, 0x0
    const/16 v30, 0x0
    const/16 v31, 0x0
    const/16 v32, 0x0
    const/16 v33, 0x0
    const/16 v34, 0x0
    const/16 v35, 0x0
    const/16 v36, 0x0
    const/16 v37, 0x0
    const/16 v38, 0x0
    const/16 v39, 0x0
    const/16 v40, 0x0
    invoke-direct/range {v3 .. v40}, Lcom/gracenote/mmid/MobileSDK/GNSearchResponse;-><init>(Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Lcom/gracenote/mmid/MobileSDK/GNCoverArt;Ljava/lang/String;Ljava/lang/String;[Lcom/gracenote/mmid/MobileSDK/GNLinkData;[Lcom/gracenote/mmid/MobileSDK/GNLinkData;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;[Lcom/gracenote/mmid/MobileSDK/GNDescriptor;Lcom/gracenote/mmid/MobileSDK/GNTwelveToneSMFMF;ZLjava/lang/String;)V

    const/4 v1, 0x1
    new-array v1, v1, [Lcom/gracenote/mmid/MobileSDK/GNSearchResponse;
    const/4 v2, 0x0
    aput-object v3, v1, v2
    invoke-virtual {v0, v1}, Lcom/gracenote/mmid/MobileSDK/GNSearchResult;->setResponses([Lcom/gracenote/mmid/MobileSDK/GNSearchResponse;)V
    return-object v0

    :cond_nomatch
    const/4 v1, 0x0
    invoke-virtual {v0, v1}, Lcom/gracenote/mmid/MobileSDK/GNSearchResult;->setErrCode(I)V
    const/16 v1, 0x2329
    invoke-virtual {v0, v1}, Lcom/gracenote/mmid/MobileSDK/GNSearchResult;->setStatusCode(I)V
    return-object v0
.end method
"""
        res_text = res_text + res_helper.replace("__COVER_BASE__", cover_base)

    revival_task_smali = f""".class public Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;
.super Ljava/lang/Object;
.implements Ljava/lang/Runnable;

.field private final cb:Lcom/sonyericsson/trackid/model/android/d/h/b/a;
.field private final pcm:[B
.field private final rate:I

.method public constructor <init>(Lcom/sonyericsson/trackid/model/android/d/h/b/a;[BI)V
    .locals 0
    invoke-direct {{p0}}, Ljava/lang/Object;-><init>()V
    iput-object p1, p0, Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;->cb:Lcom/sonyericsson/trackid/model/android/d/h/b/a;
    iput-object p2, p0, Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;->pcm:[B
    iput p3, p0, Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;->rate:I
    return-void
.end method

.method public run()V
    .locals 4
    iget-object v0, p0, Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;->pcm:[B
    iget v1, p0, Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;->rate:I
    const-string v2, "{recognize_url}"
    invoke-static {{v2, v0, v1}}, Lcom/sonymobile/trackidcommon/util/TrackIdRevivalHttp;->recognize(Ljava/lang/String;[BI)[Ljava/lang/String;
    move-result-object v1
    invoke-static {{v1}}, Lcom/gracenote/mmid/MobileSDK/GNSearchResult;->fromTrackIdMatch([Ljava/lang/String;)Lcom/gracenote/mmid/MobileSDK/GNSearchResult;
    move-result-object v1
    iget-object v2, p0, Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;->cb:Lcom/sonyericsson/trackid/model/android/d/h/b/a;
    const/4 v3, 0x0
    invoke-interface {{v2, v1, v0, v3}}, Lcom/sonyericsson/trackid/model/android/d/h/b/a;->a(Lcom/gracenote/mmid/MobileSDK/GNSearchResult;[BI)V
    return-void
.end method
"""

    pattern = re.compile(
        r"(\.method public final a\(Lcom/sonyericsson/trackid/model/android/d/h/b/a;\[BII\)V\n).*?(\.end method)",
        re.DOTALL,
    )
    if not pattern.search(svc_text):
        return False
    replacement = (
        r"\1"
        "    .locals 2\n\n"
        "    invoke-interface {p1}, Lcom/sonyericsson/trackid/model/android/d/h/b/a;->a()V\n\n"
        "    new-instance v0, Ljava/lang/Thread;\n\n"
        "    new-instance v1, Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;\n\n"
        "    invoke-direct {v1, p1, p2, p4}, Lcom/sonyericsson/trackid/model/android/d/h/b/d$RevivalTask;-><init>(Lcom/sonyericsson/trackid/model/android/d/h/b/a;[BI)V\n\n"
        "    invoke-direct {v0, v1}, Ljava/lang/Thread;-><init>(Ljava/lang/Runnable;)V\n\n"
        "    invoke-virtual {v0}, Ljava/lang/Thread;->start()V\n\n"
        "    return-void\n"
        r"\2"
    )
    new_svc_text = pattern.sub(replacement, svc_text, count=1)
    inject_revival_http_helper(apk_dir, dry_run)
    print(f"[OK] Patched 3.81 GNSearchServiceImpl + GNSearchResult -> {recognize_url}")
    if not dry_run:
        backup_file(gn_res)
        gn_res.write_text(res_text, encoding="utf-8")
        backup_file(gn_svc)
        gn_svc.write_text(new_svc_text, encoding="utf-8")
        task_path = gn_svc.parent / "d$RevivalTask.smali"
        task_path.write_text(revival_task_smali, encoding="utf-8")
    return True


def patch_360_recognition(apk_dir: Path, dry_run: bool) -> bool:
    fp_impl = find_smali(apk_dir, "com/sonyericsson/trackid/model/android/a/a/a/f.smali")
    if fp_impl is None:
        return False
    text = fp_impl.read_text(encoding="utf-8")
    if "PCM:" in text:
        print("[INFO] 3.60 FingerprintServiceImpl already patched.")
        return False
    pattern = re.compile(
        r"(\.method public final a\(Lcom/sonyericsson/trackid/model/android/a/a/a/g;\[BI\)V\n).*?(\.end method)",
        re.DOTALL,
    )
    if not pattern.search(text):
        return False
    replacement = (
        r"\1"
        "    .locals 3\n\n"
        "    invoke-interface {p1}, Lcom/sonyericsson/trackid/model/android/a/a/a/g;->a()V\n\n"
        "    const/4 v0, 0x2\n\n"
        "    invoke-static {p2, v0}, Landroid/util/Base64;->encodeToString([BI)Ljava/lang/String;\n\n"
        "    move-result-object v0\n\n"
        "    new-instance v1, Ljava/lang/StringBuilder;\n\n"
        "    const-string v2, \"PCM:\"\n\n"
        "    invoke-direct {v1, v2}, Ljava/lang/StringBuilder;-><init>(Ljava/lang/String;)V\n\n"
        "    invoke-virtual {v1, p3}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;\n\n"
        "    const-string v2, \":\"\n\n"
        "    invoke-virtual {v1, v2}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n\n"
        "    invoke-virtual {v1, v0}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n\n"
        "    invoke-virtual {v1}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;\n\n"
        "    move-result-object v0\n\n"
        "    invoke-virtual {v0}, Ljava/lang/String;->getBytes()[B\n\n"
        "    move-result-object v0\n\n"
        "    invoke-interface {p1, v0}, Lcom/sonyericsson/trackid/model/android/a/a/a/g;->a([B)V\n\n"
        "    return-void\n"
        r"\2"
    )
    new_text = pattern.sub(replacement, text, count=1)
    print("[OK] Patched 3.60 FingerprintServiceImpl to send PCM payload to /trackid3/mobile/musicinfo/3.0/")
    if not dry_run:
        backup_file(fp_impl)
        fp_impl.write_text(new_text, encoding="utf-8")
    return True


def patch_custom_recognition(apk_dir: Path, new_url: str, dry_run: bool) -> bool:
    """
    Redirects TrackID audio recognition from Gracenote GNSDK to <new_url>/recognize:
    1. IdentificationThread.getFingerPrint() encodes captured PCM audio as 'PCM:<sampleRate>:<base64>'.
    2. GracenoteResponse.mTrackingResult is made public so GracenoteQuery can populate it directly.
    3. GracenoteQuery.queryWithRetries() POSTs the PCM payload to <new_url>/recognize and builds TrackingResult.
    """
    recognize_url = new_url.rstrip("/") + "/recognize"

    # 1. IdentificationThread.smali
    id_thread = apk_dir / "smali_classes2/com/sonyericsson/trackid/tracking/IdentificationThread.smali"
    if not id_thread.exists():
        if patch_43_recognition(apk_dir, recognize_url, dry_run):
            return True
        if patch_40_recognition(apk_dir, recognize_url, dry_run):
            return True
        if patch_381_recognition(apk_dir, recognize_url, dry_run):
            return True
        if patch_360_recognition(apk_dir, dry_run):
            return True
        print("[WARN] Recognition classes not found; skipping custom recognition patch.")
        return False

    id_text = id_thread.read_text(encoding="utf-8")
    fp_pattern = re.compile(
        r"(\.method private getFingerPrint\(Lcom/sonyericsson/trackid/tracking/AudioBlocks;\)V\n)"
        r".*?"
        r"(\.end method)",
        re.DOTALL,
    )
    if not fp_pattern.search(id_text):
        print("[WARN] Could not locate getFingerPrint(AudioBlocks) in IdentificationThread.smali.")
        return False

    fp_replacement = (
        r"\1"
        "    .locals 3\n"
        "    .param p1, \"minAudioBlocks\"    # Lcom/sonyericsson/trackid/tracking/AudioBlocks;\n\n"
        "    const/4 v2, 0x0\n\n"
        "    iput-object v2, p0, Lcom/sonyericsson/trackid/tracking/IdentificationThread;->mFingerprint:Ljava/lang/String;\n\n"
        "    invoke-static {}, Lcom/sonyericsson/trackid/tracking/broadcast/Broadcast;->listening()V\n\n"
        "    :goto_0\n"
        "    invoke-direct {p0}, Lcom/sonyericsson/trackid/tracking/IdentificationThread;->cancelled()Z\n\n"
        "    move-result v2\n\n"
        "    if-nez v2, :cond_done\n\n"
        "    invoke-direct {p0}, Lcom/sonyericsson/trackid/tracking/IdentificationThread;->hasLookupMaxDurationExceeded()Z\n\n"
        "    move-result v2\n\n"
        "    if-nez v2, :cond_done\n\n"
        "    invoke-direct {p0, p1}, Lcom/sonyericsson/trackid/tracking/IdentificationThread;->waitForEnoughAudioBytes(Lcom/sonyericsson/trackid/tracking/AudioBlocks;)[B\n\n"
        "    move-result-object v0\n\n"
        "    invoke-direct {p0}, Lcom/sonyericsson/trackid/tracking/IdentificationThread;->cancelled()Z\n\n"
        "    move-result v2\n\n"
        "    if-nez v2, :cond_done\n\n"
        "    if-eqz v0, :goto_0\n\n"
        "    const/4 v1, 0x2\n\n"
        "    invoke-static {v0, v1}, Landroid/util/Base64;->encodeToString([BI)Ljava/lang/String;\n\n"
        "    move-result-object v0\n\n"
        "    new-instance v1, Ljava/lang/StringBuilder;\n\n"
        "    invoke-direct {v1}, Ljava/lang/StringBuilder;-><init>()V\n\n"
        "    const-string v2, \"PCM:\"\n\n"
        "    invoke-virtual {v1, v2}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n\n"
        "    iget v2, p0, Lcom/sonyericsson/trackid/tracking/IdentificationThread;->mSampleRate:I\n\n"
        "    invoke-virtual {v1, v2}, Ljava/lang/StringBuilder;->append(I)Ljava/lang/StringBuilder;\n\n"
        "    const-string v2, \":\"\n\n"
        "    invoke-virtual {v1, v2}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n\n"
        "    invoke-virtual {v1, v0}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n\n"
        "    invoke-virtual {v1}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;\n\n"
        "    move-result-object v2\n\n"
        "    iput-object v2, p0, Lcom/sonyericsson/trackid/tracking/IdentificationThread;->mFingerprint:Ljava/lang/String;\n\n"
        "    :cond_done\n"
        "    return-void\n"
        r"\2"
    )
    new_id_text = fp_pattern.sub(fp_replacement, id_text, count=1)

    # 2. GracenoteResponse.smali
    gn_resp = apk_dir / "smali_classes2/com/sonyericsson/trackid/tracking/gracenote/GracenoteResponse.smali"
    if not gn_resp.exists():
        print(f"[WARN] GracenoteResponse.smali not found at {gn_resp}; skipping custom recognition patch.")
        return False

    resp_text = gn_resp.read_text(encoding="utf-8")
    new_resp_text = resp_text.replace(
        ".field private mTrackingResult:Lcom/sonyericsson/trackid/tracking/TrackingResult;",
        ".field public mTrackingResult:Lcom/sonyericsson/trackid/tracking/TrackingResult;",
        1,
    )

    # 3. GracenoteQuery.smali
    gn_query = apk_dir / "smali_classes2/com/sonyericsson/trackid/tracking/gracenote/GracenoteQuery.smali"
    if not gn_query.exists():
        print(f"[WARN] GracenoteQuery.smali not found at {gn_query}; skipping custom recognition patch.")
        return False

    query_text = gn_query.read_text(encoding="utf-8")
    q_pattern = re.compile(
        r"(\.method private queryWithRetries\(\)V\n)"
        r".*?"
        r"(\.end method)",
        re.DOTALL,
    )
    if not q_pattern.search(query_text):
        print("[WARN] Could not locate queryWithRetries() in GracenoteQuery.smali.")
        return False

    q_replacement = (
        r"\1"
        "    .locals 6\n\n"
        "    new-instance v0, Lcom/sonyericsson/trackid/tracking/gracenote/GracenoteResponse;\n\n"
        "    invoke-direct {v0}, Lcom/sonyericsson/trackid/tracking/gracenote/GracenoteResponse;-><init>()V\n\n"
        "    iput-object v0, p0, Lcom/sonyericsson/trackid/tracking/gracenote/GracenoteQuery;->mGnResponse:Lcom/sonyericsson/trackid/tracking/gracenote/GracenoteResponse;\n\n"
        "    :try_start_0\n"
        "    iget-object v2, p0, Lcom/sonyericsson/trackid/tracking/gracenote/GracenoteQuery;->mFingerprint:Ljava/lang/String;\n\n"
        "    if-eqz v2, :cond_ret\n\n"
        "    new-instance v1, Ljava/net/URL;\n\n"
        f"    const-string v3, \"{recognize_url}\"\n\n"
        "    invoke-direct {v1, v3}, Ljava/net/URL;-><init>(Ljava/lang/String;)V\n\n"
        "    invoke-virtual {v1}, Ljava/net/URL;->openConnection()Ljava/net/URLConnection;\n\n"
        "    move-result-object v1\n\n"
        "    check-cast v1, Ljava/net/HttpURLConnection;\n\n"
        "    const-string v3, \"POST\"\n\n"
        "    invoke-virtual {v1, v3}, Ljava/net/HttpURLConnection;->setRequestMethod(Ljava/lang/String;)V\n\n"
        "    const/4 v3, 0x1\n\n"
        "    invoke-virtual {v1, v3}, Ljava/net/HttpURLConnection;->setDoOutput(Z)V\n\n"
        "    const/16 v3, 0x2710\n\n"
        "    invoke-virtual {v1, v3}, Ljava/net/HttpURLConnection;->setConnectTimeout(I)V\n\n"
        "    const/16 v3, 0x4e20\n\n"
        "    invoke-virtual {v1, v3}, Ljava/net/HttpURLConnection;->setReadTimeout(I)V\n\n"
        "    const-string v3, \"Content-Type\"\n\n"
        "    const-string v4, \"text/plain; charset=utf-8\"\n\n"
        "    invoke-virtual {v1, v3, v4}, Ljava/net/HttpURLConnection;->setRequestProperty(Ljava/lang/String;Ljava/lang/String;)V\n\n"
        "    const-string v3, \"UTF-8\"\n\n"
        "    invoke-virtual {v2, v3}, Ljava/lang/String;->getBytes(Ljava/lang/String;)[B\n\n"
        "    move-result-object v2\n\n"
        "    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->getOutputStream()Ljava/io/OutputStream;\n\n"
        "    move-result-object v3\n\n"
        "    invoke-virtual {v3, v2}, Ljava/io/OutputStream;->write([B)V\n\n"
        "    invoke-virtual {v3}, Ljava/io/OutputStream;->flush()V\n\n"
        "    invoke-virtual {v3}, Ljava/io/OutputStream;->close()V\n\n"
        "    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->getResponseCode()I\n\n"
        "    move-result v2\n\n"
        "    const/16 v3, 0xc8\n\n"
        "    if-ne v2, v3, :cond_disc\n\n"
        "    new-instance v2, Ljava/io/BufferedReader;\n\n"
        "    new-instance v3, Ljava/io/InputStreamReader;\n\n"
        "    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->getInputStream()Ljava/io/InputStream;\n\n"
        "    move-result-object v4\n\n"
        "    const-string v5, \"UTF-8\"\n\n"
        "    invoke-direct {v3, v4, v5}, Ljava/io/InputStreamReader;-><init>(Ljava/io/InputStream;Ljava/lang/String;)V\n\n"
        "    invoke-direct {v2, v3}, Ljava/io/BufferedReader;-><init>(Ljava/io/Reader;)V\n\n"
        "    new-instance v3, Ljava/lang/StringBuilder;\n\n"
        "    invoke-direct {v3}, Ljava/lang/StringBuilder;-><init>()V\n\n"
        "    :loop_read\n"
        "    invoke-virtual {v2}, Ljava/io/BufferedReader;->readLine()Ljava/lang/String;\n\n"
        "    move-result-object v4\n\n"
        "    if-eqz v4, :cond_done_read\n\n"
        "    invoke-virtual {v3, v4}, Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;\n\n"
        "    goto :loop_read\n\n"
        "    :cond_done_read\n"
        "    invoke-virtual {v2}, Ljava/io/BufferedReader;->close()V\n\n"
        "    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->disconnect()V\n\n"
        "    new-instance v2, Lorg/json/JSONObject;\n\n"
        "    invoke-virtual {v3}, Ljava/lang/StringBuilder;->toString()Ljava/lang/String;\n\n"
        "    move-result-object v3\n\n"
        "    invoke-direct {v2, v3}, Lorg/json/JSONObject;-><init>(Ljava/lang/String;)V\n\n"
        "    const-string v3, \"match\"\n\n"
        "    const/4 v4, 0x0\n\n"
        "    invoke-virtual {v2, v3, v4}, Lorg/json/JSONObject;->optBoolean(Ljava/lang/String;Z)Z\n\n"
        "    move-result v3\n\n"
        "    if-eqz v3, :cond_ret\n\n"
        "    new-instance v3, Lcom/sonyericsson/trackid/tracking/TrackingResult;\n\n"
        "    invoke-direct {v3}, Lcom/sonyericsson/trackid/tracking/TrackingResult;-><init>()V\n\n"
        "    const/4 v4, 0x1\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonyericsson/trackid/tracking/TrackingResult;->setIsMatch(Z)V\n\n"
        "    const-string v5, \"\"\n\n"
        "    const-string v4, \"id\"\n\n"
        "    invoke-virtual {v2, v4, v5}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;\n\n"
        "    move-result-object v4\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonyericsson/trackid/tracking/TrackingResult;->setGracenoteId(Ljava/lang/String;)V\n\n"
        "    const-string v4, \"track\"\n\n"
        "    invoke-virtual {v2, v4, v5}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;\n\n"
        "    move-result-object v4\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonyericsson/trackid/tracking/TrackingResult;->setTitle(Ljava/lang/String;)V\n\n"
        "    const-string v4, \"artist\"\n\n"
        "    invoke-virtual {v2, v4, v5}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;\n\n"
        "    move-result-object v4\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonyericsson/trackid/tracking/TrackingResult;->setArtist(Ljava/lang/String;)V\n\n"
        "    const-string v4, \"album\"\n\n"
        "    invoke-virtual {v2, v4, v5}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;\n\n"
        "    move-result-object v4\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonyericsson/trackid/tracking/TrackingResult;->setAlbumName(Ljava/lang/String;)V\n\n"
        "    const-string v4, \"albumArtist\"\n\n"
        "    invoke-virtual {v2, v4, v5}, Lorg/json/JSONObject;->optString(Ljava/lang/String;Ljava/lang/String;)Ljava/lang/String;\n\n"
        "    move-result-object v4\n\n"
        "    invoke-virtual {v3, v4}, Lcom/sonyericsson/trackid/tracking/TrackingResult;->setAlbumArtist(Ljava/lang/String;)V\n\n"
        "    iput-object v3, v0, Lcom/sonyericsson/trackid/tracking/gracenote/GracenoteResponse;->mTrackingResult:Lcom/sonyericsson/trackid/tracking/TrackingResult;\n\n"
        "    goto :cond_ret\n\n"
        "    :cond_disc\n"
        "    invoke-virtual {v1}, Ljava/net/HttpURLConnection;->disconnect()V\n"
        "    :try_end_0\n"
        "    .catch Ljava/lang/Exception; {:try_start_0 .. :try_end_0} :catch_0\n\n"
        "    :cond_ret\n"
        "    return-void\n\n"
        "    :catch_0\n"
        "    move-exception v1\n\n"
        "    const-string v2, \"Custom recognize failed\"\n\n"
        "    invoke-static {v2, v1}, Lcom/sonymobile/trackidcommon/util/Log;->w(Ljava/lang/String;Ljava/lang/Throwable;)V\n\n"
        "    return-void\n"
        r"\2"
    )
    new_query_text = q_pattern.sub(q_replacement, query_text, count=1)

    print(f"[OK] Patched IdentificationThread + GracenoteQuery -> {recognize_url}")
    if not dry_run:
        backup_file(id_thread)
        id_thread.write_text(new_id_text, encoding="utf-8")
        backup_file(gn_resp)
        gn_resp.write_text(new_resp_text, encoding="utf-8")
        backup_file(gn_query)
        gn_query.write_text(new_query_text, encoding="utf-8")
    return True


def patch_ssl_pinning(apk_dir: Path, dry_run: bool) -> bool:
    """
    Replaces createHttpStack() in TrackIdNetwork.smali so it returns a plain
    HurlStack without PinningCertTrustManager, allowing custom HTTPS certs.
    """
    target = find_smali(apk_dir, "com/sonymobile/trackidcommon/util/TrackIdNetwork.smali")
    if target is None:
        print(f"[WARN] TrackIdNetwork.smali not found at {target}; skipping SSL pinning patch.")
        return False

    text = target.read_text(encoding="utf-8")
    pattern = re.compile(
        r"(\.method private static createHttpStack\(\)Lcom/android/volley/toolbox/HttpStack;\n)"
        r".*?"
        r"(\.end method)",
        re.DOTALL,
    )
    if not pattern.search(text):
        print("[WARN] Could not locate createHttpStack() in TrackIdNetwork.smali.")
        return False

    if "sUrlRewriter" in text:
        replacement = (
            r"\1"
            "    .locals 2\n\n"
            "    new-instance v0, Lcom/android/volley/toolbox/HurlStack;\n\n"
            "    sget-object v1, Lcom/sonymobile/trackidcommon/util/TrackIdNetwork;->sUrlRewriter:Lcom/android/volley/toolbox/HurlStack$UrlRewriter;\n\n"
            "    invoke-direct {v0, v1}, Lcom/android/volley/toolbox/HurlStack;-><init>(Lcom/android/volley/toolbox/HurlStack$UrlRewriter;)V\n\n"
            "    return-object v0\n"
            r"\2"
        )
    else:
        replacement = (
            r"\1"
            "    .locals 1\n\n"
            "    new-instance v0, Lcom/android/volley/toolbox/HurlStack;\n\n"
            "    invoke-direct {v0}, Lcom/android/volley/toolbox/HurlStack;-><init>()V\n\n"
            "    return-object v0\n"
            r"\2"
        )
    new_text = pattern.sub(replacement, text, count=1)
    print("[OK] Patched TrackIdNetwork.createHttpStack() to bypass PinningCertTrustManager.")
    if not dry_run:
        backup_file(target)
        target.write_text(new_text, encoding="utf-8")
    return True


def patch_cleartext_manifest(apk_dir: Path, dry_run: bool) -> bool:
    manifest = apk_dir / "AndroidManifest.xml"
    if not manifest.exists():
        print("[WARN] AndroidManifest.xml not found; skipping cleartext traffic flag.")
        return False

    text = manifest.read_text(encoding="utf-8")
    if "android:usesCleartextTraffic" in text:
        new_text = re.sub(r'android:usesCleartextTraffic="(?:true|false)"', 'android:usesCleartextTraffic="true"', text)
    else:
        new_text = text.replace("<application ", '<application android:usesCleartextTraffic="true" ', 1)

    if new_text == text:
        print("[INFO] AndroidManifest.xml already allows cleartext traffic.")
        return False

    print('[OK] Added android:usesCleartextTraffic="true" to AndroidManifest.xml.')
    if not dry_run:
        backup_file(manifest)
        manifest.write_text(new_text, encoding="utf-8")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="Patch Sony TrackID extracted APK server URLs")
    parser.add_argument("apk_dir", help="Path to apktool-extracted TrackID directory")
    parser.add_argument("--url", required=True, help="Replacement base URL ending with /meta/v0.8/ (e.g. http://192.168.1.50:8080/meta/v0.8/)")
    parser.add_argument("--bypass-ssl-pinning", action="store_true", help="Disable PinningCertTrustManager in TrackIdNetwork.smali for custom HTTPS")
    parser.add_argument("--allow-cleartext", action="store_true", help="Set android:usesCleartextTraffic=\"true\" in AndroidManifest.xml (for HTTP on Android 9+)")
    parser.add_argument("--skip-mic-fix", action="store_true", help="Do not patch AudioSource.isAudioSourceAvailable()")
    parser.add_argument("--skip-country-fix", action="store_true", help="Do not patch ConfigManager/CountryDetails empty country fallback")
    parser.add_argument("--skip-recognize-fix", action="store_true", help="Do not redirect Gracenote audio recognition to /recognize")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files")
    args = parser.parse_args()

    apk_dir = Path(args.apk_dir).resolve()
    if not apk_dir.is_dir():
        print(f"[ERROR] Directory not found: {apk_dir}", file=sys.stderr)
        sys.exit(1)

    new_url = args.url if args.url.endswith("/") else args.url + "/"
    if not (new_url.startswith("http://") or new_url.startswith("https://")):
        print("[ERROR] --url must start with http:// or https://", file=sys.stderr)
        sys.exit(1)

    patch_server_api_manager(apk_dir, new_url, args.dry_run)
    if not args.skip_mic_fix:
        patch_audio_source_check(apk_dir, args.dry_run)
    if not args.skip_country_fix:
        patch_country_code_fallback(apk_dir, args.dry_run)
    if not args.skip_recognize_fix:
        patch_custom_recognition(apk_dir, new_url, args.dry_run)
    if args.bypass_ssl_pinning:
        patch_ssl_pinning(apk_dir, args.dry_run)
    if args.allow_cleartext or new_url.startswith("http://"):
        patch_cleartext_manifest(apk_dir, args.dry_run)

    if args.dry_run:
        print("[DRY-RUN] No files were modified.")
    else:
        print("[DONE] Next: rebuild with `apktool b` and sign with `apksigner`.")


if __name__ == "__main__":
    main()