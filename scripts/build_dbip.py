import csv
import gzip
import ipaddress
import os
import re
import struct
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError

# Известные IPv6-префиксы облаков, CDN, DNS/инфраструктуры, Apple и крупных хостеров
CLOUD_CDN_IPV6_CIDRS = [
    # Google / YouTube / gstatic / googleapis / Cloud
    "2001:4860::/32",
    "2404:6800::/32",
    "2607:f8b0::/32",
    "2800:3f0::/32",
    "2a00:1450::/32",
    "2c0f:fb50::/32",
    # Cloudflare
    "2400:cb00::/32",
    "2606:4700::/32",
    "2803:f800::/32",
    "2405:b500::/32",
    "2405:8100::/32",
    "2a06:98c0::/29",
    "2c0f:f248::/32",
    # Amazon Web Services (AWS / CloudFront / Route53)
    "2406:da00::/32",
    "2600:1f00::/24",
    "2600:1f10::/24",
    "2600:1f20::/24",
    "2600:1f40::/23",
    "2600:9000::/28",
    "2620:107:3000::/44",
    "2a05:d000::/24",
    "2a05:d010::/32",
    "2a05:d014::/32",
    "2a05:d018::/32",
    # Fastly CDN
    "2a04:4e40::/32",
    # Akamai CDN / Linode
    "2600:1400::/24",
    "2600:3c00::/32",
    "2600:3c01::/32",
    "2600:3c02::/32",
    "2600:3c03::/32",
    "2600:3c04::/32",
    "2400:8900::/32",
    "2400:8901::/32",
    "2400:8902::/32",
    "2a01:7e00::/32",
    "2a01:7e01::/32",
    "2a02:26f0::/29",
    "2a02:26f8::/29",
    # Microsoft / Azure / GitHub
    "2603:1000::/24",
    "2620:1ec:800::/48",
    "2620:1ec:900::/48",
    "2620:1ec:a00::/48",
    "2620:1ec:c00::/48",
    # Meta / Instagram / WhatsApp CDN
    "2a03:2880::/32",
    "2620:0:1c00::/40",
    # Apple / iCloud / APNs
    "2620:149:4::/48",
    "2a01:b740::/32",
    "2403:300:a42::/48",
    # Oracle Cloud (OCI)
    "2603:c020::/32",
    "2a02:c200::/32",
    # Alibaba / Tencent Cloud
    "2400:7fc0::/32",
    "2402:4e00::/32",
    # Bunny CDN / Gcore / EdgeCenter / Imperva
    "2a02:6ea0::/32",
    "2a03:90c0::/32",
    "2a0d:1880::/32",
    "2a02:e980::/29",
    # Hetzner / OVH / DigitalOcean / Vultr / Scaleway / Contabo / Leaseweb
    "2a01:4f8::/32",
    "2a01:4f9::/32",
    "2001:41d0::/32",
    "2402:1f00::/32",
    "2604:a880::/32",
    "2400:6180::/32",
    "2001:19f0::/32",
    "2a05:f480::/32",
    "2001:bc8::/32",
    "2a02:c207::/32",
    "2a00:1630::/32",
    # Yandex / VK / Selectel / Timeweb / Reg.ru
    "2a02:6b8::/32",
    "2a00:1148::/32",
    "2a00:ab00::/32",
    "2a03:6f00::/32",
    "2a00:f940::/32",
]


def _month_candidates_utc() -> list[tuple[str, str, str]]:
    now = datetime.now(timezone.utc)
    cur_y, cur_m = now.year, now.month
    prev_y = cur_y - 1 if cur_m == 1 else cur_y
    prev_m = 12 if cur_m == 1 else cur_m - 1
    return [
        (f"{cur_y:04d}", f"{cur_m:02d}", f"{cur_y:04d}-{cur_m:02d}"),
        (f"{prev_y:04d}", f"{prev_m:02d}", f"{prev_y:04d}-{prev_m:02d}"),
    ]


def _build_candidate_urls(template_url: str) -> list[str]:
    has_placeholder = any(
        token in template_url for token in ("{YYYY-MM}", "{ym}", "{YYYY}", "{MM}")
    )
    if has_placeholder:
        urls = []
        for y, m, ym in _month_candidates_utc():
            u = (
                template_url.replace("{YYYY-MM}", ym)
                .replace("{ym}", ym)
                .replace("{YYYY}", y)
                .replace("{MM}", m)
            )
            if u not in urls:
                urls.append(u)
        return urls

    match = re.search(r"(\d{4}-\d{2})(\.csv\.gz(?:\?.*)?)$", template_url)
    if match:
        suffix = match.group(2)
        prefix = template_url[: match.start(1)]
        urls = []
        for _, _, ym in _month_candidates_utc():
            u = f"{prefix}{ym}{suffix}"
            if u not in urls:
                urls.append(u)
        if template_url not in urls:
            urls.append(template_url)
        return urls

    return [template_url]


def download_source_gz(out_gz: Path) -> None:
    raw_url = os.environ.get("GEODATA_SOURCE_URL", "").strip()
    if not raw_url:
        raise RuntimeError("GEODATA_SOURCE_URL environment variable is not set")

    candidates = _build_candidate_urls(raw_url)
    last_err: Exception | None = None

    for idx, url in enumerate(candidates, start=1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                out_gz.write_bytes(resp.read())
            print(f"Downloaded geodata archive (candidate #{idx})")
            return
        except HTTPError as exc:
            print(f"Skip candidate #{idx}: HTTP {exc.code}")
            last_err = exc
        except Exception as exc:
            print(f"Skip candidate #{idx}: {exc}")
            last_err = exc

    raise RuntimeError(f"Failed to download geodata archive: {last_err}")


def parse_ranges(gz_path: Path, version: int) -> list[tuple[int, int, bytes]]:
    ranges = []
    with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 3:
                continue
            start_s, end_s, cc = row[0].strip(), row[1].strip(), row[2].strip().upper()
            try:
                s_ip = ipaddress.ip_address(start_s)
                e_ip = ipaddress.ip_address(end_s)
            except ValueError:
                continue
            if s_ip.version != version or e_ip.version != version:
                continue
            if len(cc) != 2 or not cc.isascii():
                cc = "ZZ"
            s_int = int(s_ip)
            e_int = int(e_ip)
            if s_int <= e_int:
                ranges.append((s_int, e_int, cc.encode("ascii")))
    ranges.sort(key=lambda x: (x[0], x[1]))
    return ranges


def build_allow_intervals(cidrs: list[str]) -> list[tuple[int, int]]:
    raw = []
    for cidr in cidrs:
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if net.version == 6:
            raw.append((int(net.network_address), int(net.broadcast_address)))
    if not raw:
        return []
    raw.sort(key=lambda x: (x[0], x[1]))
    merged = [raw[0]]
    for s_int, e_int in raw[1:]:
        prev_s, prev_e = merged[-1]
        if s_int <= prev_e + 1:
            merged[-1] = (prev_s, max(prev_e, e_int))
        else:
            merged.append((s_int, e_int))
    return merged


def clip_ranges_to_networks(
    ranges: list[tuple[int, int, bytes]],
    allow_intervals: list[tuple[int, int]],
) -> list[tuple[int, int, bytes]]:
    if not ranges or not allow_intervals:
        return []

    clipped = []
    r_idx = 0
    a_idx = 0
    n_ranges = len(ranges)
    n_allow = len(allow_intervals)

    while r_idx < n_ranges and a_idx < n_allow:
        rs, re, cc = ranges[r_idx]
        as_, ae = allow_intervals[a_idx]

        if re < as_:
            r_idx += 1
            continue
        if ae < rs:
            a_idx += 1
            continue

        ov_s = max(rs, as_)
        ov_e = min(re, ae)
        if ov_s <= ov_e:
            clipped.append((ov_s, ov_e, cc))

        if re <= ae:
            r_idx += 1
        else:
            a_idx += 1

    clipped.sort(key=lambda x: (x[0], x[1]))
    return clipped


def write_binary(
    ranges: list[tuple[int, int, bytes]],
    out_bin: Path,
    ip_bytes_len: int,
    max_ip: int,
    compress_gz: bool = False,
) -> int:
    struct_fmt = f"!{ip_bytes_len}s2s"
    record_size = ip_bytes_len + 2
    out_bin.parent.mkdir(parents=True, exist_ok=True)

    written = 0
    cursor = 0
    last_cc = None
    buf = bytearray()

    def emit(ip_int: int, cc_bytes: bytes) -> None:
        nonlocal written
        ip_raw = ip_int.to_bytes(ip_bytes_len, byteorder="big")
        buf.extend(struct.pack(struct_fmt, ip_raw, cc_bytes))
        written += 1

    for s_int, e_int, cc_bytes in ranges:
        if e_int < cursor:
            continue
        if s_int > cursor:
            if last_cc != b"ZZ":
                emit(cursor, b"ZZ")
                last_cc = b"ZZ"
            cursor = s_int
        if last_cc != cc_bytes:
            emit(cursor, cc_bytes)
            last_cc = cc_bytes
        if e_int >= max_ip:
            cursor = max_ip + 1
            break
        cursor = e_int + 1

    if cursor <= max_ip and last_cc != b"ZZ":
        emit(cursor, b"ZZ")

    if len(buf) == 0 or len(buf) % record_size != 0:
        raise RuntimeError(
            f"Invalid binary buffer size for {out_bin}: {len(buf)} bytes (record={record_size})"
        )

    if compress_gz:
        with out_bin.open("wb") as raw_out, gzip.GzipFile(
            filename=out_bin.stem, mode="wb", fileobj=raw_out, mtime=0
        ) as gz:
            gz.write(buf)
    else:
        out_bin.write_bytes(buf)

    return written


def main() -> int:
    if len(sys.argv) not in (3, 4):
        print(
            "Usage: build_dbip.py <out_dbip_v4> <out_dbip_v6> [out_dbip_v6_full(.gz)]",
            file=sys.stderr,
        )
        return 2

    out_v4 = Path(sys.argv[1])
    out_v6 = Path(sys.argv[2])
    out_v6_full = Path(sys.argv[3]) if len(sys.argv) == 4 else None
    tmp_gz = out_v4.parent / ".geodata-source.csv.gz"

    download_source_gz(tmp_gz)
    try:
        v4_ranges = parse_ranges(tmp_gz, 4)
        v6_all = parse_ranges(tmp_gz, 6)
        v6_allow = build_allow_intervals(CLOUD_CDN_IPV6_CIDRS)
        v6_ranges = clip_ranges_to_networks(v6_all, v6_allow)

        count_v4 = write_binary(v4_ranges, out_v4, 4, (1 << 32) - 1, compress_gz=False)
        count_v6 = write_binary(v6_ranges, out_v6, 16, (1 << 128) - 1, compress_gz=False)

        count_v6_full = None
        if out_v6_full is not None:
            count_v6_full = write_binary(
                v6_all,
                out_v6_full,
                16,
                (1 << 128) - 1,
                compress_gz=out_v6_full.suffix == ".gz",
            )
    finally:
        tmp_gz.unlink(missing_ok=True)

    print(f"v4: {count_v4} entries ({out_v4.stat().st_size} bytes) -> {out_v4}")
    print(
        f"v6 (filtered): {count_v6} entries from {len(v6_ranges)} intervals "
        f"({out_v6.stat().st_size} bytes) -> {out_v6}"
    )
    if out_v6_full is not None and count_v6_full is not None:
        print(
            f"v6 (full): {count_v6_full} entries "
            f"({out_v6_full.stat().st_size} bytes) -> {out_v6_full}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
