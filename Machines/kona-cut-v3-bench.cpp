#include <chrono>
#include <iomanip>
#include <iostream>
#include <map>
#include <memory>
#include <numeric>
#include <optional>
#include <random>
#include <set>
#include "Machines/kona-bench-affinity.hpp"
#include "Machines/kona-cut-v3.hpp"
#include "Networking/Server.h"

namespace
{
using namespace KonaCutV3;
using Clock = std::chrono::steady_clock;
using Ring = Z2<64>;
using Pair = SharePair<64>;

struct Metric
{
    double ms = 0, communication_ms = 0, dcf_eval_ms = 0, dcf_correction_ms = 0;
    uint64_t bytes = 0, actions = 0, rounds = 0, evaluations = 0, items = 0;

    Metric& operator+=(const Metric& rhs)
    {
        ms += rhs.ms;
        communication_ms += rhs.communication_ms;
        dcf_eval_ms += rhs.dcf_eval_ms;
        dcf_correction_ms += rhs.dcf_correction_ms;
        bytes += rhs.bytes;
        actions += rhs.actions;
        rounds += rhs.rounds;
        evaluations += rhs.evaluations;
        items += rhs.items;
        return *this;
    }
};

struct Batch
{
    string phase, backend;
    size_t layer, width;
    Metric metric;
};

void print_metric(const Metric& metric, bool detailed = false)
{
    std::cout << " online_ms=" << metric.ms
              << " sent_bytes=" << metric.bytes
              << " theoretical_rounds=" << metric.rounds
              << " exchange_rounds=" << metric.actions / 2
              << " transport_actions=" << metric.actions
              << " dcf_evaluate_calls=" << metric.evaluations
              << " items=" << metric.items
              << " ms_per_item=" << (metric.items ? metric.ms / metric.items : 0);
    if (detailed)
        std::cout << " communication_ms=" << metric.communication_ms
                  << " local_wall_ms=" << metric.ms - metric.communication_ms
                  << " dcf_eval_ms=" << metric.dcf_eval_ms
                  << " dcf_correction_ms=" << metric.dcf_correction_ms
                  << " dcf_local_ms=" << metric.dcf_eval_ms + metric.dcf_correction_ms;
}

vector<int> parse_cpus(const string& value)
{
    vector<int> cpus;
    std::string_view remaining(value);
    for (;;)
    {
        const auto comma = remaining.find(',');
        const auto item = remaining.substr(0, comma);
        int cpu = -1;
        const auto parsed = std::from_chars(item.data(), item.data() + item.size(), cpu);
        if (parsed.ec != std::errc() || parsed.ptr != item.data() + item.size() ||
                cpu < 0 || cpu >= CPU_SETSIZE)
            throw std::invalid_argument("invalid CPU list");
        cpus.push_back(cpu);
        if (comma == remaining.npos)
            return cpus;
        remaining.remove_prefix(comma + 1);
    }
}

void validate_cpu_groups(const std::array<vector<int>, 2>& groups, int cores)
{
    cpu_set_t inherited;
    if (sched_getaffinity(0, sizeof(inherited), &inherited))
        throw std::runtime_error("cannot read inherited CPU affinity");
    std::set<std::pair<string, string>> physical;
    std::set<string> types;
    for (int party = 0; party < 2; ++party)
    {
        const auto& group = groups[party];
        if (group.size() != size_t(cores) || group.front() != KonaBenchAffinity::cpu_for_party(party))
            throw std::invalid_argument("CPU groups must match the core budget and start at CPU 0/2");
        for (int cpu : group)
        {
            if (!CPU_ISSET(cpu, &inherited))
                throw std::invalid_argument("requested CPU is outside inherited affinity");
            const auto package = KonaBenchAffinity::topology(cpu, "physical_package_id");
            const auto core = KonaBenchAffinity::topology(cpu, "core_id");
            if (package == "UNKNOWN" || core == "UNKNOWN" || !physical.emplace(package, core).second)
                throw std::invalid_argument("CPU groups require distinct, known visible physical cores");
            const auto type = KonaBenchAffinity::topology(cpu, "core_type");
            if (type != "UNKNOWN")
                types.insert(type);
        }
    }
    if (types.size() > 1)
        throw std::invalid_argument("mixed CPU core types");
}

int run(int argc, char** argv)
{
    const auto setup_start = Clock::now();
    const std::set<string> keys = {"--n", "--k", "--blocks", "--block-sizes",
            "--profile", "--chunking", "-p", "-pn", "-h",
            "--block-execution", "--block-backend", "--cores-per-party", "--p0-cpus",
            "--p1-cpus", "--fixture", "--measurement", "--warmup", "--terminal-dcf", "--study-front-cutoff", "--study-terminal-cutoff"};
    std::map<string, string> args;
    bool describe = false;
    for (int i = 1; i < argc; ++i)
    {
        string key = argv[i];
        if (key == "--describe" && !describe)
        {
            describe = true;
            continue;
        }
        if (!keys.count(key) || i + 1 == argc || args.count(key))
            throw std::invalid_argument("unknown, duplicate or incomplete argument: " + key);
        args.emplace(key, argv[++i]);
    }
    if (args.count("--blocks") + args.count("--block-sizes") != 1)
        throw std::invalid_argument("specify exactly one of --blocks and --block-sizes");
    const int n = positive(args.at("--n")), k = positive(args.at("--k"));
    const auto layout = args.count("--blocks") ?
            blocks_layout(n, positive(args.at("--blocks"))) : explicit_layout(args.at("--block-sizes"));
    const string profile = args.count("--profile") ? args.at("--profile") : "wan";
    const string chunking = args.count("--chunking") ? args.at("--chunking") : "off";
    if (chunking != "off" && chunking != "on")
        throw std::invalid_argument("--chunking must be on or off");
    const string party_text = args.count("-p") ? args.at("-p") : "0";
    if (party_text != "0" && party_text != "1")
        throw std::invalid_argument("party must be 0 or 1");
    const int party = party_text == "0" ? 0 : 1;
    const int port = args.count("-pn") ? positive(args.at("-pn")) : 37000;
    if (port < 1024 || port > 64000)
        throw std::invalid_argument("port must be between 1024 and 64000");

    const bool study = args.count("--block-execution");
    const string mode = study ? args.at("--block-execution") : "legacy";
    const string measurement = args.count("--measurement") ? args.at("--measurement") : "validation";
    const string warmup_arg = args.count("--warmup") ? args.at("--warmup") : "0";
    if ((measurement != "validation" && measurement != "performance") ||
            (warmup_arg != "0" && warmup_arg != "1"))
        throw std::invalid_argument("expected validation/performance and 0/1 warmup");
    const bool performance = measurement == "performance";
    const bool warmup_enabled = warmup_arg == "1";
    const bool parallel_terminal = args.count("--terminal-dcf");
    if (parallel_terminal && (mode != "parallel" || args.at("--terminal-dcf") != "parallel"))
        throw std::invalid_argument("--terminal-dcf parallel requires parallel block execution");
    if (parallel_terminal)
        std::cout << "terminal_dcf_execution=parallel\n";
    const string fixture_kind = args.count("--fixture") ? args.at("--fixture") : "unique";
    const int cores = args.count("--cores-per-party") ? positive(args.at("--cores-per-party")) : 1;
    if (study)
    {
        if ((mode != "isolated" && mode != "fused" && mode != "parallel") ||
                !args.count("--block-backend") || args.at("--block-backend") != "dcf" ||
                chunking != "off" || (fixture_kind != "unique" && fixture_kind != "ties"))
            throw std::invalid_argument("block execution requires topk, chunking off and explicit DCF");
        if (KonaTable3::active || KonaDealerDcf::active)
            throw std::invalid_argument("block execution study requires cached L2 material");
    }
    else if (args.count("--block-backend") || args.count("--cores-per-party") ||
            args.count("--p0-cpus") || args.count("--p1-cpus") || args.count("--fixture") ||
            args.count("--measurement") || args.count("--warmup"))
        throw std::invalid_argument("study options require --block-execution");
    if ((cores != 1 && cores != 2 && cores != 4) || (mode != "parallel" && cores != 1) ||
            args.count("--p0-cpus") != args.count("--p1-cpus") ||
            (cores > 1 && !args.count("--p0-cpus")) ||
            (args.count("--p0-cpus") && mode != "parallel"))
        throw std::invalid_argument("invalid block execution core budget or CPU lists");
    const std::array<vector<int>, 2> cpu_groups = args.count("--p0-cpus") ?
            std::array<vector<int>, 2>{parse_cpus(args.at("--p0-cpus")), parse_cpus(args.at("--p1-cpus"))} :
            std::array<vector<int>, 2>{vector<int>{0}, vector<int>{2}};
    if (mode == "parallel" && (cores > 1 || args.count("--p0-cpus")))
        validate_cpu_groups(cpu_groups, cores);

    Policy policy, front_policy;
    const bool has_study_cutoff = args.count("--study-front-cutoff") || args.count("--study-terminal-cutoff");
    const bool dynamic_front = args.count("--study-front-cutoff") && args.at("--study-front-cutoff") != "fixed";
    if (has_study_cutoff && (!study || mode=="isolated" || !args.count("--study-front-cutoff") ||
            !args.count("--study-terminal-cutoff")))
        throw std::invalid_argument("study cutoffs require fused or parallel block execution");
    auto parse_study_cutoff = [&](const string& flag) {
        const auto& value = args.at(flag);
        return value == "0" ? std::numeric_limits<size_t>::max() : size_t(positive(value));
    };
    if (has_study_cutoff)
    {
        policy.threshold_override = parse_study_cutoff("--study-terminal-cutoff");
        if (dynamic_front)
        {
            front_policy.threshold_override = parse_study_cutoff("--study-front-cutoff");
            std::cout << "study_front_threshold=" << front_policy.threshold_override << '\n';
        }
    }
    const size_t threshold = policy.threshold_for(profile);
    KonaBenchAffinity::bind_fixed_cpu(describe ? 0 : party);
    KonaBenchConfig::ScopedChunking chunks(chunking == "on");
    const auto plan_start = Clock::now();
    const auto plan = prepare(n, k, layout);
    const auto isolated = mode == "isolated" ? prepare_isolated_levels(plan) : IsolatedLevels{};
    const auto plan_ms = std::chrono::duration<double, std::milli>(Clock::now()-plan_start).count();
    vector<int> keeps;
    for (const auto& block : plan.blocks.plan.blocks)
        keeps.push_back(block.keep);
    std::cout << std::fixed << std::setprecision(9)
              << "n=" << n << "\nk=" << k << "\nparty=" << party
              << "\nprofile=" << profile << "\nthreshold=" << threshold
              << "\nchunking=" << chunking << "\ndcf_chunk=" << KonaBenchConfig::dcf_chunk()
              << "\nscs_mul_chunk=" << KonaBenchConfig::mul_chunk()
              << "\nplan_ms=" << plan_ms
              << "\nnetwork_structural_depth=" << plan.blocks.plan.block_depth + plan.terminal.depth
              << "\nlayout=" << layout_string(layout) << "\nblock_keeps=" << layout_string(keeps)
              << "\ncandidate_count=" << plan.terminal.input_count
              << "\nblock_comparators=" << plan.blocks.plan.block_comparators
              << "\nmatrix_comparators=" << plan.terminal.matrix_comparators
              << "\nrank_mask_comparators=" << plan.terminal.mask_comparators
              << "\noutput_scope=" << (plan.terminal.direct ? "ordered_topk" : "candidate_mask")
              << "\nfixture=cut-v3-permuted-unique-distance-v1\n";
    for (size_t i = 0; i < layout.size(); ++i)
    {
        const auto& block = plan.blocks.plan.blocks[i];
        std::cout << "CUT_BLOCK block=" << i << " begin=" << block.real_begin
                  << " length=" << block.real_size << " candidates=" << block.keep << '\n';
    }
    for (size_t depth = 0; depth < plan.blocks.fused_block_levels.size(); ++depth)
        std::cout << "CUT_PLAN layer=" << depth << " width="
                  << plan.blocks.fused_block_levels[depth].size() / 2 << '\n';
    if (describe)
        return 0;
    if (study)
        std::cout << "block_execution=" << mode << "\nblock_backend=" << (dynamic_front ? "DYNAMIC" : "DCF") << "\nfixture=" << fixture_kind
                  << "\nmeasurement=" << measurement << "\nwarmup_runs=" << warmup_arg
                  << "\ncores_per_party=" << cores << "\nmaterial_mode=cached-l2"
                  << "\nparallel_scope=" << (mode == "parallel" ? "DCF-local-parallel" : "none") << '\n';

    // Public synthetic fixture with unique distances and row IDs as labels.
    // The existing DCF material and PCR/SCS benchmark paths are used unchanged.
    vector<int> distances(n);
    std::iota(distances.begin(), distances.end(), 0);
    std::mt19937_64 fixture_rng(0x6375747633ULL);
    std::shuffle(distances.begin(), distances.end(), fixture_rng);
    if (fixture_kind == "ties")
        for (auto& distance : distances)
            distance /= 3;
    vector<Pair> work(n), reference(k);
    uint64_t fixture_checksum = 1469598103934665603ULL;
    auto share = [&](uint64_t value) {
        Ring mask(static_cast<mp_limb_t>(fixture_rng()));
        return party == 0 ? mask : Ring(static_cast<mp_limb_t>(value)) - mask;
    };
    for (int i = 0; i < n; ++i)
    {
        work[i] = {share(distances[i]), share(i)};
        if (!study && distances[i] < k)
            reference[distances[i]] = {Ring(distances[i]), Ring(i)};
        fixture_checksum = (fixture_checksum ^ uint64_t(distances[i])) * 1099511628211ULL;
    }

    vector<std::pair<int, int>> clear_candidates;
    vector<size_t> candidate_mask;
    vector<int> wires;
    uint64_t candidate_checksum=1469598103934665603ULL;
    if (study)
    {
        wires.resize(n);
        std::iota(wires.begin(), wires.end(), 0);
        for (const auto& layer : plan.blocks.fused_block_levels)
            for (size_t i = 0; i < layer.size(); i += 2)
                if (distances[wires[layer[i]]] > distances[wires[layer[i + 1]]])
                    std::swap(wires[layer[i]], wires[layer[i + 1]]);
        for (const auto& source : plan.blocks.plan.blocks)
            for (int i = 0; i < source.keep; ++i)
            {
                const auto row = wires[source.real_begin + source.network.output_wires[i]];
                clear_candidates.emplace_back(distances[row], row);
                candidate_checksum=(candidate_checksum^uint64_t(distances[row]))*1099511628211ULL;
                candidate_checksum=(candidate_checksum^uint64_t(row))*1099511628211ULL;
            }
        vector<size_t> order(clear_candidates.size());
        std::iota(order.begin(), order.end(), 0);
        std::stable_sort(order.begin(), order.end(), [&](size_t a, size_t b) {
            return clear_candidates[a].first < clear_candidates[b].first;
        });
        candidate_mask.resize(clear_candidates.size());
        for (int i = 0; i < k; ++i)
        {
            candidate_mask[order[i]] = 1;
            const auto& [distance, row] = clear_candidates[order[i]];
            reference[i] = {Ring(distance), Ring(row)};
        }
    }

    std::unique_ptr<KonaLocal::Executor> executor;
    if (mode == "parallel")
        executor = std::make_unique<KonaLocal::Executor>(cpu_groups[party], [] { bigint::init_thread(); }, performance);
    uint64_t input_share_checksum = 1469598103934665603ULL;
    if (study)
        for (const auto& pair : work)
            for (const auto& share : pair)
                input_share_checksum = (input_share_checksum ^ share.get_limb(0)) * 1099511628211ULL;
    Names names;
    Server::start_networking(names, party, 2, args.count("-h") ? args.at("-h") : "localhost",
            port, Names::DEFAULT_PORT);
    RealTwoPartyPlayer player(names, 1 - party, 0);
    KonaDcfCompare::Compare64<64> dcf(&player, party);
    if (study)
        dcf.enable_correction_timing();
    std::cout << "fixture_checksum=" << fixture_checksum << "\nsetup_ms="
              << std::chrono::duration<double, std::milli>(Clock::now() - setup_start).count()
              << '\n';
    auto measure = [&](auto&& operation) {
        const auto before = player.total_comm();
        const auto dcf_before = dcf.get_stats();
        const auto start = Clock::now();
        operation();
        const auto end = Clock::now();
        auto comm = player.total_comm() - before;
        Metric metric;
        metric.ms = std::chrono::duration<double, std::milli>(end - start).count();
        metric.bytes = comm.sent;
        for (auto& entry : comm)
        {
            metric.actions += entry.second.rounds;
            if (study)
                metric.communication_ms += 1000 * entry.second.timer.elapsed();
        }
        const auto& dcf_after = dcf.get_stats();
        metric.evaluations = dcf_after.evaluate_calls - dcf_before.evaluate_calls;
        if (study)
        {
            metric.dcf_eval_ms = 1000 * (dcf_after.evaluate_time - dcf_before.evaluate_time).count();
            metric.dcf_correction_ms = 1000 * (dcf_after.correction_time - dcf_before.correction_time).count();
        }
        return metric;
    };

    const vector<string> block_steps={"block_compare","scs"};
    const vector<string> terminal_steps={"candidate_collect","matrix_compare","rank_local",
            "rank_mask_prepare","rank_mask"};
    struct LayerCheck
    {
        const vector<int>* indices;
        vector<Ring> bits;
        vector<Pair> touched;
    };
    struct Window
    {
        Output<64> output;
        Metric online;
        std::map<string,Metric> totals;
        vector<Batch> batches;
        vector<Metric> block_times;
        std::optional<vector<LayerCheck>> layer_checks;
        bool accounting;
    };
    struct TerminalWorker
    {
        const char* phase = nullptr;
        std::array<size_t,4> items{};
    };
    std::array<TerminalWorker,2> terminal_workers;
    auto run_window = [&](vector<Pair>& input, bool capture_layers) {
        terminal_workers = {};
        Output<64> output;
        std::optional<vector<LayerCheck>> layer_checks;
        if (capture_layers)
            layer_checks.emplace();
        std::map<string,Metric> totals;
        for(const auto& name:block_steps)totals.emplace(name,Metric{});
        for(const auto& name:terminal_steps)totals.emplace(name,Metric{});
        vector<Batch> batches;
        batches.reserve(2*plan.blocks.fused_block_levels.size()+2);
        auto record_batch=[&](const char* name,size_t layer,size_t width,Backend backend,auto operation) {
            TerminalWorker* workers = nullptr;
            if (parallel_terminal && backend == Backend::DCF)
            {
                const std::string_view phase(name);
                if (phase == "matrix_compare")
                    workers = &terminal_workers[0];
                else if (phase == "rank_mask")
                    workers = &terminal_workers[1];
                if (workers)
                {
                    workers->phase = name;
                    for (size_t i=0; i<executor->size(); ++i)
                        workers->items[i] = executor->worker_stats()[i].items;
                }
            }
            auto metric=measure(operation);
            if (workers)
                for (size_t i=0; i<executor->size(); ++i)
                    workers->items[i] = executor->worker_stats()[i].items - workers->items[i];
            metric.items=width;
            batches.push_back({name,backend==Backend::AUTO?"SCS":KonaReducedDepthHybrid::backend_name(backend),
                    layer,width,metric});
        };
        auto record_local=[&](const char* name,auto operation) {
            totals.at(name)+=measure(operation);
        };
        Metric block,terminal;
        vector<Metric> block_times(isolated.size());
        auto measure_block = [&](size_t index, auto operation) {
            block_times[index] = measure(operation);
        };
        auto check_layer = [&](const auto& shares, const auto& indices, auto&& bits) {
            auto& layer = layer_checks->emplace_back(LayerCheck{&indices, std::move(bits), {}});
            layer.touched.reserve(indices.size());
            for (int index : indices)
                layer.touched.push_back(shares[index]);
        };
        auto record_parent=[&](const char* name,auto operation) {
            (std::string_view(name)=="block_cong"?block:terminal)=measure(operation);
        };

        dcf.reset_stats();
        if (executor)
            executor->reset_stats();
        octetStream ready,peer;
        Ring(0).pack(ready);
        player.exchange_concurrent(ready,peer);
        const auto cpu_start = executor ? executor->cpu_snapshot() : vector<long long>{};
        auto online=measure([&] {
            const BlockExecution execution{study && !dynamic_front, mode == "isolated" ? &isolated : nullptr,
                    executor.get(), parallel_terminal, dynamic_front ? &front_policy : nullptr};
            if (layer_checks)
                output=KonaCutV3::execute(input,plan,profile,policy,dcf,&player,
                        record_parent,record_batch,record_local,execution,measure_block,check_layer);
            else
                output=KonaCutV3::execute(input,plan,profile,policy,dcf,&player,
                        record_parent,record_batch,record_local,execution,measure_block);
        });
        if (executor)
            executor->finish_cpu_window(cpu_start);

        bool accounting=true;
        for(auto& batch:batches) {
            auto& metric=batch.metric;
            const auto backend=batch.backend=="SCS"?Backend::AUTO:
                    batch.backend=="DCF"?Backend::DCF:Backend::PCR;
            const auto shape=batch_shape(batch.width,backend);
            metric.rounds=shape.logical;
            accounting &= metric.bytes==shape.bytes && metric.actions==2*shape.exchanges &&
                    metric.evaluations==shape.dcf_calls;
            totals.at(batch.phase)+=metric;
        }
        auto close=[&](Metric& parent,const vector<string>& steps) {
            Metric children;
            for(const auto& step:steps)children+=totals.at(step);
            accounting &= parent.bytes==children.bytes && parent.actions==children.actions &&
                    parent.evaluations==children.evaluations && parent.ms>=children.ms;
            parent.rounds=children.rounds;
            parent.items=children.items;
            Metric other;
            other.ms=parent.ms-children.ms;
            other.communication_ms=parent.communication_ms-children.communication_ms;
            return other;
        };
        totals["block_cong_other"]=close(block,block_steps);
        totals["terminal_other"]=close(terminal,terminal_steps);
        totals["block_cong"]=block;
        totals["terminal"]=terminal;
        totals["topk_other"]=close(online,{"block_cong","terminal"});
        online.items=n;
        accounting &= totals.at("block_compare").items==plan.blocks.plan.block_comparators &&
                totals.at("scs").items==totals.at("block_compare").items &&
                totals.at("matrix_compare").items==plan.terminal.matrix_comparators &&
                totals.at("rank_mask").items==plan.terminal.mask_comparators;

        return Window{std::move(output), online, std::move(totals), std::move(batches),
                std::move(block_times), std::move(layer_checks), accounting};
    };
    std::optional<Window> warmup;
    if (warmup_enabled)
    {
        auto warmup_input = work;
        warmup.emplace(run_window(warmup_input, false));
    }
    auto trial = run_window(work, study && !performance);
    const auto& [output, online, totals, batches, block_times, layer_checks, accounting] = trial;

    auto verify = [&](const Output<64>& output, const std::optional<vector<LayerCheck>>& layer_checks,
            bool report) {
        uint64_t mask_checksum=1469598103934665603ULL;
        uint64_t rank_checksum=1469598103934665603ULL;
        // Reveal synthetic outputs only after timing. Also check ordered block survivors.
        octetStream check_out, check_in;
        for (size_t i = 0; i < output.candidates.size(); ++i)
        {
            output.candidates[i][0].pack(check_out);
            output.candidates[i][1].pack(check_out);
            (output.mask.empty() ? Ring(party) : output.mask[i]).pack(check_out);
        }
        if (study)
            for (const auto& rank : output.rank)
                rank.pack(check_out);
        player.exchange_concurrent(check_out, check_in);
        vector<Pair> selected;
        bool valid = true;
        size_t block_index = 0, position = 0;
        uint64_t previous = 0;
        for (size_t i = 0; i < output.candidates.size(); ++i)
        {
            Ring distance, label, bit;
            distance.unpack(check_in);
            label.unpack(check_in);
            bit.unpack(check_in);
            distance += output.candidates[i][0];
            label += output.candidates[i][1];
            bit += output.mask.empty() ? Ring(party) : output.mask[i];
            valid &= bit.get_limb(0) <= 1;
            valid &= !position || (study ? previous <= distance.get_limb(0) : previous < distance.get_limb(0));
            if (study)
            {
                valid &= distance.get_limb(0)==uint64_t(clear_candidates[i].first) &&
                        label.get_limb(0)==uint64_t(clear_candidates[i].second) &&
                        bit.get_limb(0)==candidate_mask[i];
                mask_checksum=(mask_checksum^bit.get_limb(0))*1099511628211ULL;
            }
            previous = distance.get_limb(0);
            if (++position == size_t(keeps[block_index]))
            {
                ++block_index;
                position = 0;
            }
            if (bit.get_limb(0) == 1)
                selected.push_back({distance, label});
        }
        const auto by_distance = [](const Pair& a, const Pair& b) {
            return a[0].get_limb(0) < b[0].get_limb(0);
        };
        if (study)
            std::stable_sort(selected.begin(), selected.end(), by_distance);
        else
            std::sort(selected.begin(), selected.end(), by_distance);
        valid &= selected == reference;
        if (study)
        {
            auto expected_rank = plan.terminal.initial_rank;
            const auto& matrix = plan.terminal.matrix_idx;
            for (size_t i = 0; i < matrix.size(); i += 2)
            {
                const int left = matrix[i], right = matrix[i + 1];
                const bool greater = clear_candidates[left].first > clear_candidates[right].first;
                ++expected_rank[greater ? left : right];
            }
            bool rank_valid = output.rank.size() == expected_rank.size();
            for (size_t i = 0; i < output.rank.size(); ++i)
            {
                const auto rank = output.rank[i] + check_in.get<Ring>();
                rank_valid &= i < expected_rank.size() && rank == Ring(expected_rank[i]);
                rank_checksum=(rank_checksum^rank.get_limb(0))*1099511628211ULL;
            }
            rank_valid &= check_in.done();
            valid &= rank_valid;
            bool layer_valid = true;
            size_t checked_pairs = 0;
            uint64_t layer_checksum = 1469598103934665603ULL;
            if (layer_checks)
            {
                std::iota(wires.begin(), wires.end(), 0);
                octetStream layer_out, layer_in;
                for (const auto& layer : *layer_checks)
                    for (size_t i = 0; i < layer.touched.size(); ++i)
                    {
                        layer.bits[i].pack(layer_out);
                        layer.touched[i][0].pack(layer_out);
                        layer.touched[i][1].pack(layer_out);
                    }
                player.exchange_concurrent(layer_out, layer_in);
                for (const auto& layer : *layer_checks)
                    for (size_t i = 0; i < layer.touched.size(); i += 2)
                    {
                        const auto& indices = *layer.indices;
                        auto& left = wires[indices[i]];
                        auto& right = wires[indices[i + 1]];
                        const bool swap = distances[left] > distances[right];
                        if (swap)
                            std::swap(left, right);
                        for (size_t side = 0; side < 2; ++side)
                        {
                            const auto index = i + side;
                            const auto bit = layer.bits[index] + layer_in.get<Ring>();
                            const auto distance = layer.touched[index][0] + layer_in.get<Ring>();
                            const auto label = layer.touched[index][1] + layer_in.get<Ring>();
                            const int row = wires[indices[index]];
                            layer_valid &= bit == Ring(int(swap)) &&
                                    distance == Ring(distances[row]) && label == Ring(row);
                            for (const auto& value : {Ring(indices[index]), bit, distance, label})
                                layer_checksum = (layer_checksum ^ value.get_limb(0)) * 1099511628211ULL;
                        }
                        ++checked_pairs;
                    }
                layer_valid &= layer_in.done() && checked_pairs == plan.blocks.plan.block_comparators;
                valid &= layer_valid;
            }
            auto plain_sorted = distances;
            std::sort(plain_sorted.begin(), plain_sorted.end());
            for (size_t i = 0; i < selected.size() && i < size_t(k); ++i)
                valid &= selected[i][0].get_limb(0)==uint64_t(plain_sorted[i]);
            uint64_t candidate_share_checksum=1469598103934665603ULL;
            for (const auto& pair : output.candidates)
                for (const auto& value : pair)
                    candidate_share_checksum=(candidate_share_checksum^value.get_limb(0))*1099511628211ULL;
            if (report)
                std::cout << "candidate_checksum=" << candidate_checksum
                      << "\ncandidate_share_checksum=" << candidate_share_checksum
                      << "\ninput_share_checksum=" << input_share_checksum << "\nmask_checksum=" << mask_checksum
                      << "\nrank_checksum=" << rank_checksum << "\nrank_correctness=" << (rank_valid ? "PASS" : "FAIL")
                      << "\nlayer_checksum=" << layer_checksum << "\nchecked_block_pairs=" << checked_pairs
                      << "\nlayer_correctness=" << (layer_checks ? (layer_valid ? "PASS" : "FAIL") : "SKIPPED") << '\n';
        }

        return valid;
    };
    const bool valid = verify(output, layer_checks, true);
    bool warmup_valid = true;
    if (warmup)
    {
        const auto& warm = warmup->online;
        const bool warmup_output_valid = verify(warmup->output, warmup->layer_checks, false);
        const bool warmup_accounting = warmup->accounting && warm.bytes == online.bytes &&
                warm.rounds == online.rounds && warm.actions == online.actions &&
                warm.evaluations == online.evaluations && warm.items == online.items;
        warmup_valid = warmup_output_valid && warmup_accounting;
        std::cout << "CUT_WARMUP correctness=" << (warmup_output_valid ? "PASS" : "FAIL")
                  << " accounting=" << (warmup_accounting ? "PASS" : "FAIL");
        print_metric(warm, true);
        std::cout << '\n';
    }

    for (const auto& batch : batches)
    {
        std::cout << "CUT_BATCH phase=" << batch.phase << " layer=" << batch.layer
                  << " width=" << batch.width << " backend=" << batch.backend;
        print_metric(batch.metric, study);
        std::cout << '\n';
    }
    for (const auto& [name,metric]:totals)
    {
        const bool executed=(name!="matrix_compare"||metric.items) &&
                (name!="block_compare"||metric.items) && (name!="scs"||metric.items) &&
                ((name!="rank_local"&&name!="rank_mask"&&name!="rank_mask_prepare")||!plan.terminal.direct);
        std::cout << "CUT_PHASE phase=" << name << " executed=" << executed;
        print_metric(metric, study);
        std::cout << '\n';
    }
    std::cout << "CUT_PHASE phase=topk executed=1";
    print_metric(online, study);
    std::cout << "\ntopk_online_ms=" << online.ms << '\n';
    for (size_t b = 0; b < block_times.size(); ++b)
    {
        auto metric = block_times[b];
        metric.rounds = metric.actions / 2;
        metric.items = metric.evaluations / 2;
        std::cout << "CUT_ISOLATED_BLOCK block=" << b << " length=" << layout[b];
        print_metric(metric, true);
        std::cout << '\n';
    }
    if (executor)
    {
        const auto& timing = executor->stage_timing();
        std::cout << "CUT_LOCAL stages=" << timing.stages << " wall_ms=" << timing.wall_ms
                  << " dispatch_ms=" << timing.dispatch_ms << " wait_ms=" << timing.wait_ms
                  << " cpu_scope=" << (performance ? "online_window" : "worker_ranges") << '\n';
        for (const auto& stage : terminal_workers)
            if (stage.phase)
                for (size_t i=0; i<executor->size(); ++i)
                    std::cout << "CUT_PCM_WORKER phase=" << stage.phase << " worker=" << i
                              << " cpu=" << executor->worker_stats()[i].cpu
                              << " items=" << stage.items[i] << '\n';
        for (size_t i = 0; i < executor->size(); ++i)
        {
            const auto& worker = executor->worker_stats()[i];
            std::cout << "CUT_WORKER worker=" << i << " cpu=" << worker.cpu
                      << " core=" << KonaBenchAffinity::topology(worker.cpu, "core_id")
                      << " siblings=" << KonaBenchAffinity::topology(worker.cpu, "thread_siblings_list")
                      << " core_type=" << KonaBenchAffinity::topology(worker.cpu, "core_type")
                      << " tasks=" << worker.tasks << " items=" << worker.items << " cpu_ms=" << worker.cpu_ms << '\n';
        }
    }
    std::cout << "accounting_check=" << (accounting ? "PASS" : "FAIL")
              << "\ncorrectness=" << (valid ? "PASS" : "FAIL") << std::endl;
    return accounting && valid && warmup_valid ? 0 : 1;
}
}

int main(int argc, char** argv)
{
    try { return run(argc, argv); }
    catch (const std::exception& error)
    {
        std::cerr << "error=" << error.what() << '\n';
        return 1;
    }
}
