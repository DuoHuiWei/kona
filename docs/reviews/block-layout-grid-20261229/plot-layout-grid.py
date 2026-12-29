"""Render the archived Top-k comparison as a self-contained SVG."""
import argparse
import csv
import math
from pathlib import Path

PANELS = {
    "super-dc": "Super-DC · 10 Gbps / 0.05 ms",
    "lan": "LAN · 1 Gbps / 0.5 ms",
    "mid-lan": "Mid-LAN · 500 Mbps / 2 ms",
    "mid-wan": "Mid-WAN · 100 Mbps / 8 ms",
    "wan": "WAN · 40 Mbps / 20 ms",
}
COLORS = {"A": "#B65432", "B": "#266A9C", "D": "#17785D"}
LEGEND = {"A": "Isolated (1 core)", "B": "Fused (1 core)", "D": "Parallel (2 cores)"}
LAYOUTS = (2, 4, 8)


def figure(rows):
    yield '<svg xmlns="http://www.w3.org/2000/svg" width="1320" height="1040" viewBox="0 0 1320 1040" role="img" aria-labelledby="title desc">'
    yield '<title id="title">Cut-v3 Top-k latency by network and block layout</title>'
    yield '<desc id="desc">Bars show median full online latency over three balanced trials. Whiskers show minimum and maximum. Panel axes vary by network.</desc>'
    yield '<rect width="1320" height="1040" fill="#ffffff"/>'
    yield '<g font-family="sans-serif" fill="#182733">'
    yield '<text x="48" y="46" font-size="28" font-weight="700">Cut-v3 Top-k latency by block layout</text>'
    yield '<text x="48" y="73" font-size="15" fill="#405362">N = 4096, k = 5 · Bars show medians, whiskers show min–max (3 repetitions) · Panel axes vary</text>'
    for index, (mode, color) in enumerate(COLORS.items()):
        x = 48 + 185 * index
        yield f'<rect x="{x}" y="91" width="16" height="12" rx="2" fill="{color}"/>'
        yield f'<text x="{x+24}" y="102" font-size="14">{LEGEND[mode]}</text>'

    for panel, (network, title) in enumerate(PANELS.items()):
        column, row = panel % 2, panel // 2
        x, y = 48 + 628 * column, 128 + 292 * row
        left, right = x + 62, x + 582
        top, bottom = y + 45, y + 238
        all_rows = [rows[network, blocks, mode] for blocks in LAYOUTS for mode in COLORS]
        greatest = max(float(value["max"]) for value in all_rows)
        raw_step = greatest / 4
        magnitude = 10 ** math.floor(math.log10(raw_step))
        tick = next(magnitude * candidate for candidate in (1, 2, 2.5, 5, 10)
                    if magnitude * candidate >= raw_step)
        max_y = math.ceil(greatest * 1.10 / tick) * tick

        def height(value):
            return bottom - (bottom - top) * value / max_y

        yield f'<text x="{x}" y="{y+20}" font-size="18" font-weight="700">{title}</text>'
        yield f'<text x="{x}" y="{y+36}" font-size="11" fill="#405362">ms</text>'
        for i in range(round(max_y / tick) + 1):
            value = i * tick
            pos = height(value)
            yield f'<path d="M{left},{pos:.2f}H{right}" stroke="#DDE4E9"/>'
            yield f'<text x="{left-8}" y="{pos+4:.2f}" font-size="11" text-anchor="end">{value:,.0f}</text>'
        for group, blocks in enumerate(LAYOUTS):
            center = left + (group + 0.5) * (right - left) / len(LAYOUTS)
            yield f'<text x="{center:.2f}" y="{bottom+23}" font-size="13" text-anchor="middle">{blocks} blocks</text>'
            for index, (mode, color) in enumerate(COLORS.items()):
                r = rows[network, blocks, mode]
                med, low, high = (float(r[field]) for field in ("median", "min", "max"))
                bar = center + 42 * (index - 1)
                y_med, y_low, y_high = (height(value) for value in (med, low, high))
                yield (f'<rect x="{bar-17:.2f}" y="{y_med:.2f}" width="34" '
                       f'height="{bottom-y_med:.2f}" fill="{color}"/>')
                yield (f'<path d="M{bar:.2f},{y_high:.2f}V{y_low:.2f}'
                       f'M{bar-5:.2f},{y_high:.2f}h10M{bar-5:.2f},{y_low:.2f}h10" '
                       'stroke="#263442" stroke-width="1.1"/>')
                yield (f'<text x="{bar:.2f}" y="{y_high-5:.2f}" font-size="10" '
                       f'text-anchor="middle">{med:,.0f}</text>')
    yield '</g></svg>'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    args = parser.parse_args()
    with (args.results / "summary.csv").open(newline="") as stream:
        rows = {(row["network"], int(row["blocks"]), row["configuration"]): row
                for row in csv.DictReader(stream) if row["metric"] == "topk_online_ms"}
    expected = {(network, blocks, mode) for network in PANELS for blocks in LAYOUTS for mode in COLORS}
    if set(rows) != expected:
        raise ValueError("Incomplete grid")
    (args.results / "topk-by-network-and-layout.svg").write_text("\n".join(figure(rows)) + "\n")


if __name__ == "__main__":
    main()
