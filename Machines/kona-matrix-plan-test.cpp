#include <iostream>
#include <stdexcept>
#include <limits>
#include <iomanip>
#include "kona-cut-v3-selector.hpp"

void require(bool ok, const char* message) {
    if (!ok) throw std::runtime_error(message);
}
std::vector<int> plain_mask(const KonaReducedDepthCongTopK::TerminalPlan& plan,
        const std::vector<int>& values, int k) {
    auto rank=plan.initial_rank;
    if(rank.empty()) rank.assign(values.size(),0);
    for(size_t p=0;p<plan.matrix_idx.size();p+=2) {
        int i=plan.matrix_idx[p],j=plan.matrix_idx[p+1];
        int c=values[i]>values[j]; rank[i]+=c; rank[j]+=1-c;
    }
    for(auto& r:rank) r=r<k;
    return rank;
}
void selector_regression()
{
    using namespace KonaCutV3::Selector;
    CongShapes cached(true), depth_only(false);
    for (int n = 1; n <= 96; ++n)
        for (int k = 1; k <= n; ++k)
        {
            const auto network = KonaCongTopK::build_cong_network(n, k);
            const auto& s = cached.sort(n, k);
            const auto& d = depth_only.sort(n, k);
            require(s.outputs == int(network.output_wires.size()) && s.outputs == d.outputs,
                    "selector Cong output count mismatch");
            require(s.depth == network.levels.size() && s.depth == d.depth && d.widths.empty(),
                    "selector Cong depth mismatch");
            for (size_t i = 0; i < s.depth; ++i)
                require(s.widths[i] == network.levels[i].size(), "selector Cong width mismatch");
        }
    struct Case { int n, k; vector<size_t> blocks, depths; };
    const vector<Case> cases = {{1023,5,{2,4,8},{32,28,24}}, {1024,5,{2,4,8},{32,28,24}},
        {768,31,{2,3,6},{41,35,29}}, {1536,5,{2,3,6},{36,32,28}},
        {65536,5,{2,4,8},{56,52,48}}, {512,2,{4,8,16},{15,13,11}},
        {199,31,{2,4,7},{}}, {1,1,{},{}}, {2,1,{},{}}};
    const NetworkCost lan{.5L, 125000, 192};
    for (const auto& c : cases)
    {
        const auto scan = scan_depth_drops(c.n, c.k);
        require(scan.drops.size() == c.blocks.size(), "wrong number of depth drops");
        for (size_t i = 0; i < c.blocks.size(); ++i)
        {
            const auto& p = scan.layouts[scan.drops[i]];
            require(p.blocks() == c.blocks[i], "unexpected first layout at depth drop");
            if (!c.depths.empty())
                require(p.depth == c.depths[i], "unexpected depth drop");
        }
        const auto chosen = select_candidates(scan, c.k, lan);
        const auto& p = scan.layouts[chosen.selected];
        const auto d = std::find_if(chosen.records.begin(), chosen.records.end(),
                [&](const auto& r) { return r.point == chosen.selected; });
        verify_plan(KonaCutV3::prepare(c.n, c.k, p.layout()), p, c.k, d->cost, lan);
    }
    const auto tail = summarize_layout({256,256,1}, 5, cached);
    require(tail.q == 25 && tail.m == 11, "short-tail terminal size");
    require(std::abs(lan.compare_ms(192) - (.5L + 192 * (8.L/125000 + dcf_ms_per_compare))) < 1e-12L &&
            std::abs(lan.compare_ms(193) - (4.L + 193 * (70.L/125000 + pcr_ms_per_compare))) < 1e-12L &&
            lan.compare_ms(0) == 0,
            "threshold or zero-width estimate");
    Cost baseline, candidate;
    baseline.dcf = 100;
    baseline.total_ms = 100;
    candidate.dcf = 110;
    candidate.total_ms = 90;
    require(!decide(1, 0, candidate, baseline).accepted, "strict break-even must retain baseline");
    candidate.total_ms = 89;
    require(decide(2, 0, candidate, baseline).accepted, "later candidate must still be eligible");
    const auto base = estimate_baseline({{193, 10}, 0, 0, 5}, lan);
    const auto negative = estimate_layout({{12}, 10, 5, 5}, base, lan);
    require(negative.delta_dcf == -2 && negative.delta_pcr == 193 &&
            negative.omit_compare_delta && negative.compare_saved_ms == 0 &&
            negative.scs_saved_ms > 0, "negative net count must omit the entire compare delta");
    std::cout << "PASS selector structure for N=1..96, all k, known depth drops and cost boundaries\n";
}

// Recover the old fixed-layout experiment for comparison with saved CSV.
// Each row supplies N k tau beta theta and the two concrete candidate layouts.
void selector_replay()
{
    using namespace KonaCutV3::Selector;
    int n, k;
    string first, second;
    NetworkCost net;
    std::cout << std::setprecision(18);
    while (std::cin >> n >> k >> net.latency_ms >> net.bandwidth_Bms >> net.threshold >> first >> second)
    {
        net.validate();
        CongShapes shapes(true);
        vector<LayoutShape> layouts{summarize_layout({n}, k, shapes)};
        const auto base = estimate_baseline(layouts[0], net);
        vector<Cost> costs{base};
        size_t selected = 0;
        for (const auto& layout : {first, second})
        {
            layouts.push_back(summarize_layout(KonaCutV3::explicit_layout(layout), k, shapes));
            costs.push_back(estimate_layout(layouts.back(), base, net));
            size_t point = costs.size() - 1;
            if (decide(point, selected, costs.back(), costs[selected]).accepted)
                selected = point;
        }
        std::cout << selected;
        for (const auto& c : costs)
            std::cout << ' ' << c.total_ms << ' ' << c.comparisons() << ' ' << c.dcf << ' '
                      << c.pcr << ' ' << c.q << ' ' << c.m << ' ' << c.delta_dcf << ' ' << c.delta_pcr;
        for (const auto& shape : layouts)
        {
            for (size_t i = 0; i < shape.widths.size(); ++i)
                std::cout << (i ? ',' : ' ') << shape.widths[i];
        }
        std::cout << '\n';
    }
    require(std::cin.eof(), "invalid selector replay input");
}

int main(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "--selector-replay")
    {
        selector_replay();
        return 0;
    }
    using namespace KonaReducedDepthCongTopK;
    const auto p=prepare_reduced_plan(200,5);
    require(p.plan.blocks.size()==2 && p.plan.blocks[0].real_size==128 && p.plan.blocks[1].real_size==72,"partition changed");
    const auto full=prepare_matrix({5,5},5,Terminal::Full);
    const auto pruned=prepare_matrix({5,5},5,Terminal::Pruned);
    require(p.plan.block_comparators==680 && p.plan.block_depth==22,"Cong shape changed");
    require(full.matrix_comparators==45 && full.mask_comparators==10,"full shape changed");
    require(pruned.matrix_comparators==15 && pruned.mask_comparators==10,"pruned shape changed");
    for (const std::vector<int>& keeps : {std::vector<int>{5,5}, {5,3,5}, {5,5,1}, {1,1,1,1,1}})
    {
        const auto plan = prepare_matrix(keeps, 5, Terminal::Pruned);
        std::vector<int> blocks, positions, expected;
        for (size_t b = 0; b < keeps.size(); ++b)
            for (int u = 1; u <= keeps[b]; ++u)
            {
                blocks.push_back(b);
                positions.push_back(u);
            }
        for (size_t i = 0; i < blocks.size(); ++i)
            for (size_t j = i + 1; j < blocks.size(); ++j)
                if (blocks[i] != blocks[j] && positions[i] + positions[j] <= 6)
                {
                    expected.push_back(i);
                    expected.push_back(j);
                }
        require(plan.matrix_idx == expected, "pruned pair direction or order changed");
    }
    const auto single=prepare_matrix({1},1,Terminal::Pruned);
    require(single.comparators==1 && single.depth==1,"standalone single-candidate mask");
    bool rejected=false;
    try { prepare_reduced_plan(1,1); } catch (const std::runtime_error&) { rejected=true; }
    require(rejected,"frozen N=1 partition rejection changed");
    size_t checks=0;
    for(int a=0;a<=5;++a) for(int b=0;b<=3;++b) for(int c=0;c<=5;++c) {
        std::vector<int> values;
        for(int i=0;i<5;++i) values.push_back(i>=a);
        for(int i=0;i<3;++i) values.push_back(i>=b);
        for(int i=0;i<5;++i) values.push_back(i>=c);
        const auto f=prepare_matrix({5,3,5},5,Terminal::Full);
        const auto q=prepare_matrix({5,3,5},5,Terminal::Pruned);
        require(plain_mask(f,values,5)==plain_mask(q,values,5),"pruned mask differs on sorted binary blocks");
        ++checks;
    }
    const auto tail=prepare_reduced_plan(257,31);
    require(tail.plan.blocks.back().real_size==1 && tail.plan.blocks.back().keep==1,"short tail padded");
    require(!prepare_terminal(tail,Terminal::ReversePrefilter).reverse_used,"short tail must fall back");
    require(prepare_terminal(p,Terminal::ReversePrefilter).comparators==5,"two-block shortcut changed");
    const auto at=prepare_reduced_plan(199,32);
    require(at.plan.lmax==128 && !at.plan.outer_partition_cancelled &&
            at.plan.blocks.size()==2 && at.plan.blocks[0].real_size==128 &&
            at.plan.blocks[1].real_size==71,"quarter equality must still split 128+71");
    require(!tail.plan.outer_partition_cancelled,"cutoff must not use short tail length");
    for(int k : {33,100,199}) {
        const auto single=prepare_reduced_plan(199,k);
        const auto original=KonaCongTopK::build_cong_network(199,k);
        require(single.plan.lmax==128 && single.plan.outer_partition_cancelled &&
                single.plan.blocks.size()==1 && single.plan.blocks[0].real_size==199 &&
                single.plan.blocks[0].keep==k,"quarter cutoff must use one real N-sized block");
        require(single.plan.blocks[0].network.levels==original.levels &&
                single.plan.blocks[0].network.output_wires==original.output_wires,
                "fallback must preserve exact original Cong topology and output wires");
        require(single.plan.matrix.all_pairs.empty() && single.pruned_matrix_idx.empty() &&
                single.plan.matrix_comparators==0 && single.plan.total_comparators==comparator_count(original),
                "single Cong must not construct a merge matrix");
        for(auto kind : {Terminal::Full,Terminal::Pruned,Terminal::ReverseTwo,
                         Terminal::ReversePrefilter,Terminal::Obssn,Terminal::Octm}) {
            const auto terminal=prepare_terminal(single,kind);
            require(terminal.direct && !terminal.network && terminal.comparators==0 &&
                    terminal.mask_comparators==0 && terminal.input_count==size_t(k),
                    "single Cong must bypass terminal comparisons and mask");
        }
    }
    const int imax=std::numeric_limits<int>::max();
    require(should_cancel_outer_partition(imax,imax) &&
            !should_cancel_outer_partition(imax/4,imax),"4*k must not overflow int");
    std::cout << "PASS module plan and " << checks << " exhaustive sorted-block mask equivalence cases\n";
    selector_regression();
}
