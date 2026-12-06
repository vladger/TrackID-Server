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
    "http://meta-dev.acr-origin.sonymobile.com/meta/v0.8/",
    "http://meta-stage.acr-origin.sonymobile.com/meta/v0.8/",
    "http://eol-dev.acr-origin.sonymobile.com/meta/v0.8/",
]


def backup_file(path: Path) -> None:
    bak = path.with_suffix(path.suffix + ".bak")
    if not bak.exists():
        shutil.copy2(path, bak)


def patch_server_api_manager(apk_dir: Path, new_url: str, dry_run: bool) -> int:
    target = apk_dir / "smali_classes2/com/sonymobile/trackidcommon/util/ServerApiManager.smali"
    if not target.exists():
        raise FileNotFoundError(f"Missing expected file: {target}")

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


def patch_audio_source_check(apk_dir: Path, dry_run: bool) -> bool:
    """
    On Android 10+, AudioSource.isAudioSourceAvailable() tries to start a
    MediaRecorder writing to /dev/null, which fails under modern SELinux/storage
    restrictions and makes TrackID report 'Another application is using the microphone'.
    Patching it to return true lets AudioRecord open normally.
    """
    target = apk_dir / "smali_classes2/com/sonyericsson/trackid/tracking/audiosource/AudioSource.smali"
    if not target.exists():
        print(f"[WARN] AudioSource.smali not found at {target}; skipping mic check patch.")
        return False

    text = target.read_text(encoding="utf-8")
    pattern = re.compile(
        r"(\.method private isAudioSourceAvailable\(I\)Z\n)"
        r".*?"
        r"(\.end method)",
        re.DOTALL,
    )
    if not pattern.search(text):
        print("[WARN] Could not locate isAudioSourceAvailable(I)Z in AudioSource.smali.")
        return False

    replacement = (
        r"\1"
        "    .locals 1\n"
        "    .param p1, \"audioSourceId\"    # I\n\n"
        "    const/4 v0, 0x1\n\n"
        "    return v0\n"
        r"\2"
    )
    new_text = pattern.sub(replacement, text, count=1)
    if new_text == text:
        print("[INFO] AudioSource.isAudioSourceAvailable() already patched.")
        return False

    print("[OK] Patched AudioSource.isAudioSourceAvailable() to fix 'Microphone is busy' on Android 10+.")
    if not dry_run:
        backup_file(target)
        target.write_text(new_text, encoding="utf-8")
    return True


def patch_config_manager_country_code(apk_dir: Path, dry_run: bool) -> bool:
    """
    ConfigManager.getCountryCode() returns null when 'country-code' is unset in Settings.
    NowTracked.fetch() immediately calls countryCode.length(), throwing NullPointerException
    when pressing the Scan button. Patching getCountryCode() to fall back to "US" when
    TextUtils.isEmpty(v0) fixes NowTracked.fetch(), CountryDetails, LiveListLoader, and FluxApi.
    """
    target = apk_dir / "smali_classes2/com/sonymobile/trackidcommon/ConfigManager.smali"
    if not target.exists():
        print(f"[WARN] ConfigManager.smali not found at {target}; skipping ConfigManager country patch.")
        return False

    text = target.read_text(encoding="utf-8")
    method_pattern = re.compile(
        r"(\.method public static getCountryCode\(\)Ljava/lang/String;\n.*?)(\n\s*:cond_0\s*\n\s*return-object v0\s*\n\.end method)",
        re.DOTALL,
    )
    match = method_pattern.search(text)
    if not match:
        if ":cond_patched_nonempty" in text:
            print("[INFO] ConfigManager.getCountryCode() already patched.")
        else:
            print("[WARN] Could not locate expected return block in ConfigManager.getCountryCode().")
        return False

    if ":cond_patched_nonempty" in match.group(0):
        print("[INFO] ConfigManager.getCountryCode() already patched.")
        return False

    patched_tail = (
        "\n    :cond_0\n"
        "    invoke-static {v0}, Landroid/text/TextUtils;->isEmpty(Ljava/lang/CharSequence;)Z\n\n"
        "    move-result v3\n\n"
        "    if-eqz v3, :cond_patched_nonempty\n\n"
        "    const-string v0, \"US\"\n\n"
        "    :cond_patched_nonempty\n"
        "    return-object v0\n"
        ".end method"
    )
    new_text = text[:match.start(2)] + patched_tail + text[match.end(2):]
    print("[OK] Patched ConfigManager.getCountryCode() with 'US' fallback (fixes Scan NPE).")
    if not dry_run:
        backup_file(target)
        target.write_text(new_text, encoding="utf-8")
    return True


def patch_country_code_fallback(apk_dir: Path, dry_run: bool) -> bool:
    """
    Applies the root 'US' country-code fallback in ConfigManager.getCountryCode(),
    and also keeps the CountryDetails.getCountryApiHref() fallback for defense in depth.
    """
    patched_cm = patch_config_manager_country_code(apk_dir, dry_run)

    target = apk_dir / "smali_classes2/com/sonyericsson/trackid/model/CountryDetails.smali"
    if not target.exists():
        return patched_cm

    text = target.read_text(encoding="utf-8")
    anchor = "    if-nez v5, :cond_0\n"
    if anchor not in text:
        return patched_cm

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
        print(f"[WARN] IdentificationThread.smali not found at {id_thread}; skipping custom recognition patch.")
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
    target = apk_dir / "smali_classes2/com/sonymobile/trackidcommon/util/TrackIdNetwork.smali"
    if not target.exists():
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

    replacement = (
        r"\1"
        "    .locals 2\n\n"
        "    new-instance v0, Lcom/android/volley/toolbox/HurlStack;\n\n"
        "    sget-object v1, Lcom/sonymobile/trackidcommon/util/TrackIdNetwork;->sUrlRewriter:Lcom/android/volley/toolbox/HurlStack$UrlRewriter;\n\n"
        "    invoke-direct {v0, v1}, Lcom/android/volley/toolbox/HurlStack;-><init>(Lcom/android/volley/toolbox/HurlStack$UrlRewriter;)V\n\n"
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