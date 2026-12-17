#ifndef MACHINES_KONA_CUT_V3_SELECTOR_HPP
#define MACHINES_KONA_CUT_V3_SELECTOR_HPP

#include <cmath>
#include <map>
#include <tuple>
#include "Machines/kona-cut-v3.hpp"

namespace KonaCutV3::Selector
{
using Count = uint64_t;
using Widths = vector<Count>;

struct Shape
{
    int outputs = 0;
    size_t depth = 0;
    Widths widths;
};

// This mirrors the ordered Cong recursion, including the output count before
// the final truncation. Scan and cost passes use separate caches.
class CongShapes
{
    bool collect_widths;
    std::map<std::pair<int, int>, Shape> sorts;
    std::map<std::tuple<int, int, int>, Shape> merges;

    static void add_widths(Widths& to, const Widths& from, Count multiplier = 1)
    {
        to.resize(std::max(to.size(), from.size()));
        for (size_t i = 0; i < from.size(); ++i)
            to[i] += from[i] * multiplier;
    }

    Shape parallel(const Shape& a, const Shape& b, int outputs) const
    {
        Shape result{outputs, std::max(a.depth, b.depth), {}};
        if (collect_widths)
        {
            result.widths = a.widths;
            add_widths(result.widths, b.widths);
        }
        return result;
    }

    const Shape& merge(int a, int b, int k)
    {
        auto [it, insert] = merges.try_emplace({a, b, k});
        auto& result = it->second;
        if (!insert || !k)
            return result;
        if (!a || !b)
            result.outputs = std::min(a + b, k);
        else if (a == 1 && b == 1)
        {
            result = {std::min(2, k), 1, {}};
            if (collect_widths)
                result.widths.push_back(1);
        }
        else
        {
            const auto& even = merge(a / 2 + a % 2, b / 2 + b % 2, k / 2 + 1);
            const auto& odd = merge(a / 2, b / 2, k / 2);
            const int outputs = even.outputs + odd.outputs;
            result = parallel(even, odd, std::min(outputs, k));
            const int pairs = (outputs - 1) / 2;
            if (pairs > 0)
            {
                ++result.depth;
                if (collect_widths)
                    result.widths.push_back(pairs);
            }
        }
        return result;
    }

public:
    explicit CongShapes(bool collect_widths) : collect_widths(collect_widths) {}

    const Shape& sort(int n, int k)
    {
        if (n < 1 || k < 1)
            throw std::invalid_argument("Cong shape requires positive sizes");
        k = std::min(n, k);
        auto [it, insert] = sorts.try_emplace({n, k});
        auto& result = it->second;
        if (!insert)
            return result;
        if (n == 1)
            result.outputs = 1;
        else
        {
            const int split = KonaCongTopK::chunk_size(n, k);
            const auto& a = sort(split, k);
            const auto& b = sort(n - split, k);
            const auto& tail = merge(a.outputs, b.outputs, k);
            result = parallel(a, b, tail.outputs);
            result.depth += tail.depth;
            if (collect_widths)
                result.widths.insert(result.widths.end(), tail.widths.begin(), tail.widths.end());
        }
        return result;
    }

    void add_block(Widths& widths, int n, int k, Count count)
    {
        add_widths(widths, sort(n, k).widths, count);
    }
};

// A nominal layout has repeated full blocks and at most one real tail.
struct DepthPoint
{
    int nominal, length, full, tail;
    size_t block_depth = 0, depth = 0;
    size_t blocks() const { return size_t(full) + (tail != 0); }
    vector<int> layout() const
    {
        vector<int> result(full, length);
        if (tail)
            result.push_back(tail);
        return result;
    }
    string compact_layout() const
    {
        return std::to_string(full) + "x" + std::to_string(length) +
                (tail ? "+" + std::to_string(tail) : "");
    }
};

struct Scan
{
    vector<DepthPoint> layouts;
    vector<size_t> drops;
};

inline Scan scan_depth_drops(int n, int k)
{
    if (k < 1 || k > n)
        throw std::invalid_argument("require 1 <= k <= n");
    CongShapes shapes(false);
    const auto depth = shapes.sort(n, k).depth;
    Scan scan{{{1, n, 1, 0, depth, depth}}, {}};
    size_t best = depth;
    uint64_t length = uint64_t(1) << ceil_log2_positive(n);
    // First K for the next smaller power of two is ceil(N / length).
    // Every skipped nominal K generates exactly the previous layout.
    for (length /= 2; length && scan.drops.size() < 3; length /= 2)
    {
        const int l = int(length);
        const int tail = n % l;
        const size_t front = std::max(shapes.sort(l, k).depth,
                tail ? shapes.sort(tail, k).depth : size_t(0));
        scan.layouts.push_back({1 + (n - 1) / l, l, n / l, tail, front, front + 2});
        if (front + 2 < best)
        {
            best = front + 2;
            scan.drops.push_back(scan.layouts.size() - 1);
        }
    }
    return scan;
}

struct LayoutShape
{
    Widths widths;
    Count q = 0, m = 0, candidates = 0;
    size_t depth() const { return widths.size() + (q != 0) + (m != 0); }
};

// Sum min(b, k+1-u) for u in [1,a]. All inputs are bounded by
// positive int N. Cross-block pairs are bounded by N*(N-1)/2.
inline Count cross_pairs(Count a, Count b, Count k)
{
    const Count flat = std::min(a, k + 1 - b);
    const Count sloped = a - flat;
    return flat * b + sloped * (2 * k + 1 - flat - a) / 2;
}

inline LayoutShape summarize_layout(const vector<int>& layout, int k, CongShapes& shapes)
{
    std::map<int, Count> counts;
    for (int length : layout)
        ++counts[length];
    LayoutShape result;
    for (const auto& [length, count] : counts)
    {
        shapes.add_block(result.widths, length, k, count);
        const Count a = std::min(length, k);
        result.candidates += count * a;
        if (layout.size() == 1)
            continue;
        result.q += count * (count - 1) / 2 * cross_pairs(a, a, k);
        for (auto it = counts.upper_bound(length); it != counts.end(); ++it)
            result.q += count * it->second * cross_pairs(a, std::min(it->first, k), k);
    }
    if (layout.size() > 1)
        result.m = result.candidates;
    return result;
}

inline constexpr char model_version[] = "cut-v3-topk-nonnegative-v1";
inline constexpr long double dcf_ms_per_compare = 0.0192048L;
inline constexpr long double pcr_ms_per_compare = 0.0003668L;

struct NetworkCost
{
    long double latency_ms, bandwidth_Bms;
    Count threshold;

    void validate() const
    {
        if (!std::isfinite(latency_ms) || latency_ms < 0 ||
                !std::isfinite(bandwidth_Bms) || bandwidth_Bms <= 0 || !threshold)
            throw std::invalid_argument("invalid model latency, bandwidth or threshold");
    }

    long double compare_ms(Count width) const
    {
        if (!width)
            return 0;
        if (width <= threshold)
            return latency_ms + width * (8 / bandwidth_Bms + dcf_ms_per_compare);
        return 8 * latency_ms + width * (70 / bandwidth_Bms + pcr_ms_per_compare);
    }
};

struct Cost
{
    Count dcf = 0, pcr = 0, q = 0, m = 0, candidates = 0;
    int64_t delta_dcf = 0, delta_pcr = 0;
    size_t front_depth = 0, saved_layers = 0;
    bool omit_compare_delta = false;
    long double base_ms = 0, wait_saved_ms = 0, scs_saved_ms = 0, compare_saved_ms = 0;
    long double matrix_ms = 0, mask_ms = 0, total_ms = 0;
    Count front() const { return dcf + pcr; }
    Count comparisons() const { return front() + q + m; }
    long double saved_ms() const { return wait_saved_ms + scs_saved_ms + compare_saved_ms; }
};

inline Cost count_layout(const LayoutShape& shape, const NetworkCost& net)
{
    Cost c;
    c.q = shape.q; c.m = shape.m; c.candidates = shape.candidates;
    c.front_depth = shape.widths.size();
    for (Count width : shape.widths)
        (width <= net.threshold ? c.dcf : c.pcr) += width;
    return c;
}

inline Cost estimate_baseline(const LayoutShape& shape, const NetworkCost& net)
{
    Cost c = count_layout(shape, net);
    for (Count width : shape.widths)
        c.base_ms += net.compare_ms(width) + net.latency_ms + 64 * width / net.bandwidth_Bms;
    c.total_ms = c.base_ms;
    if (!std::isfinite(c.total_ms))
        throw std::invalid_argument("nonfinite baseline cost");
    return c;
}

inline Cost estimate_layout(const LayoutShape& shape, const Cost& base, const NetworkCost& net)
{
    Cost c = count_layout(shape, net);
    if (c.front_depth > base.front_depth)
        throw std::logic_error("candidate exceeds baseline front depth");
    c.saved_layers = base.front_depth - c.front_depth;
    c.delta_dcf = int64_t(base.dcf) - int64_t(c.dcf);
    c.delta_pcr = int64_t(base.pcr) - int64_t(c.pcr);
    c.omit_compare_delta = c.delta_dcf < 0 || c.delta_pcr < 0;
    c.base_ms = base.base_ms;
    c.wait_saved_ms = 2 * c.saved_layers * net.latency_ms;
    c.scs_saved_ms = 64.L * (c.delta_dcf + c.delta_pcr) / net.bandwidth_Bms;
    if (!c.omit_compare_delta)
        c.compare_saved_ms = c.delta_dcf * (8 / net.bandwidth_Bms + dcf_ms_per_compare) +
                c.delta_pcr * (70 / net.bandwidth_Bms + pcr_ms_per_compare);
    c.matrix_ms = net.compare_ms(c.q);
    c.mask_ms = net.compare_ms(c.m);
    c.total_ms = c.base_ms - c.saved_ms() + c.matrix_ms + c.mask_ms;
    if (!std::isfinite(c.total_ms))
        throw std::invalid_argument("nonfinite candidate cost");
    return c;
}

struct Decision
{
    size_t point, reference;
    Cost cost;
    long double time_reduction = 0, comparison_growth = 0;
    bool accepted = false;
    const char* reason = "baseline";
};

inline Decision decide(size_t point, size_t reference, const Cost& c, const Cost& a)
{
    Decision d{point, reference, c};
    const auto saved = a.total_ms - c.total_ms;
    const auto growth = int64_t(c.comparisons()) - int64_t(a.comparisons());
    // Zero work (N=k=1) has no depth drops. Positive work is required to
    // use a layout as the denominator of a percentage.
    if (a.total_ms <= 0 || !a.comparisons())
        throw std::logic_error("invalid reference cost for percentage comparison");
    d.time_reduction = saved / a.total_ms;
    d.comparison_growth = static_cast<long double>(growth) / a.comparisons();
    d.accepted = saved > 0 && saved * a.comparisons() > growth * a.total_ms;
    d.reason = saved <= 0 ? "not-faster" : d.accepted ? "accepted" : "comparison-growth";
    return d;
}

struct Selection
{
    vector<Decision> records;
    size_t selected = 0;
};

inline Selection select_candidates(const Scan& scan, int k, const NetworkCost& net)
{
    net.validate();
    CongShapes shapes(true);
    const auto base = estimate_baseline(summarize_layout(scan.layouts[0].layout(), k, shapes), net);
    Selection result{{{0, 0, base}}, 0};
    size_t reference_record = 0;
    for (size_t point : scan.drops)
    {
        const auto shape = summarize_layout(scan.layouts[point].layout(), k, shapes);
        if (shape.depth() != scan.layouts[point].depth)
            throw std::logic_error("width and scan depths differ");
        auto d = decide(point, result.selected, estimate_layout(shape, base, net),
                result.records[reference_record].cost);
        if (d.accepted)
        {
            result.selected = point;
            reference_record = result.records.size();
        }
        result.records.push_back(d);
    }
    return result;
}

inline void verify_plan(const KonaCutV3::Plan& plan, const DepthPoint& point, int k,
        const Cost& cost, const NetworkCost& net)
{
    CongShapes shapes(true);
    const auto shape = summarize_layout(point.layout(), k, shapes);
    const auto& levels = plan.blocks.fused_block_levels;
    if (levels.size() != shape.widths.size() ||
            plan.blocks.plan.block_depth + plan.terminal.depth != point.depth ||
            plan.blocks.plan.block_comparators != cost.front() ||
            plan.terminal.matrix_comparators != cost.q || plan.terminal.mask_comparators != cost.m ||
            plan.terminal.candidate_count != cost.candidates ||
            plan.blocks.plan.block_comparators + plan.terminal.comparators != cost.comparisons())
        throw std::logic_error("selection shape differs from execution plan");
    Count dcf = 0;
    for (size_t i = 0; i < levels.size(); ++i)
    {
        const Count width = levels[i].size() / 2;
        if (width != shape.widths[i])
            throw std::logic_error("selection layer width differs from execution plan");
        if (width <= net.threshold)
            dcf += width;
    }
    if (dcf != cost.dcf || cost.front() - dcf != cost.pcr)
        throw std::logic_error("selection backend counts differ from execution plan");
}
}
#endif
