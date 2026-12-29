#include <csignal>
#include <iomanip>
#include <numeric>
#include <random>
#include "Machines/kona-block-process-executor.hpp"
#include "Networking/Server.h"

namespace
{
using namespace KonaBlockProcess;

struct Fixture
{
    vector<int> distances;
    vector<Pair> shares;
    uint64_t input_digest = digest_seed;
    uint64_t distance_digest = digest_seed;

    Fixture(int n, const BlockPlan& block, int party, bool ties) : distances(n)
    {
        std::iota(distances.begin(), distances.end(), 0);
        std::mt19937_64 rng(0x6375747633ULL);
        std::shuffle(distances.begin(), distances.end(), rng);
        auto share = [&](int value) {
            Ring mask(static_cast<mp_limb_t>(rng()));
            return party == 0 ? mask : Ring(value) - mask;
        };
        shares.reserve(block.real_size);
        for (int i = 0; i < n; ++i)
        {
            if (ties)
                distances[i] /= 3;
            distance_digest = digest(distance_digest, distances[i]);
            Pair input{share(distances[i]), share(i)};
            for (const auto& value : input)
                input_digest = digest(input_digest, value.get_limb(0));
            if (i >= block.real_begin && i < block.real_begin + block.real_size)
                shares.push_back(input);
        }
    }
};

struct Layer
{
    vector<Ring> bits;
    vector<Pair> touched;
};

struct Window
{
    int64_t release = 0, started = 0, block_finished = 0, candidates_ready = 0;
    int64_t pcm_started = 0, finished = 0;
    int64_t candidate_local_ns = 0, ipc_ns = 0, ipc_wait_ns = 0, pcm_local_ns = 0;
    Metrics block, pcm;
    vector<Pair> candidates;
    vector<vector<Pair>> inbox;
    vector<Layer> layers;
    Output<64> output;
};

vector<vector<int>> local_levels(const Plan& plan, int block)
{
    vector<vector<int>> result;
    for (const auto& layer : plan.blocks.plan.blocks.at(block).network.levels)
    {
        auto& indices = result.emplace_back();
        for (const auto& pair : layer)
        {
            indices.push_back(pair[0]);
            indices.push_back(pair[1]);
        }
    }
    return result;
}

Window run_window(const Plan& plan, const Fixture& fixture, int block, const string& profile,
        bool validate_layers, const vector<vector<int>>& levels, const vector<int>& candidate_fds,
        const Control& control, RealTwoPartyPlayer& player, KonaDcfCompare::Compare64<64>& dcf)
{
    const auto& own = plan.blocks.plan.blocks.at(block);
    auto work = fixture.shares;
    Window result;
    dcf.reset_stats();
    if (validate_layers)
        result.layers.reserve(levels.size());
    result.release = control.barrier();
    wait_until(result.release);
    result.started = now_ns();
    for (const auto& indices : levels)
    {
        if (indices.empty())
            continue;
        vector<Ring> bits(indices.size());
        result.block.batch(indices.size()/2, Backend::DCF, player, dcf, [&] {
            dcf.compare_in_vec(work, indices, bits, true);
        });
        result.block.batch(indices.size()/2, Backend::AUTO, player, dcf, [&] {
            KonaCongKonaAdapter::ss_vec_kona_l2<64>(work, indices, bits, &player);
        });
        if (validate_layers)
        {
            auto& layer = result.layers.emplace_back(Layer{std::move(bits), {}});
            layer.touched.reserve(indices.size());
            for (int index : indices)
                layer.touched.push_back(work[index]);
        }
    }
    result.block_finished = now_ns();
    for (int i = 0; i < own.keep; ++i)
        result.candidates.push_back(work.at(own.network.output_wires.at(i)));
    const auto extracted = now_ns();
    result.candidate_local_ns = extracted - result.block_finished;
    vector<Pair> all;
    if (block)
        send_candidates(candidate_fds.at(0), result.candidates);
    else
    {
        result.inbox.push_back(result.candidates);
        for (size_t b = 1; b < plan.blocks.plan.blocks.size(); ++b)
            result.inbox.push_back(receive_candidates(candidate_fds.at(b-1), plan.blocks.plan.blocks[b].keep,
                    result.ipc_wait_ns));
        all.reserve(plan.terminal.input_count);
        for (const auto& part : result.inbox)
            all.insert(all.end(), part.begin(), part.end());
    }
    result.candidates_ready = now_ns();
    result.ipc_ns = result.candidates_ready - extracted;
    control.barrier(); // Both coordinators have collected their own party's shares.
    if (!block)
    {
        result.pcm_started = now_ns();
        const Policy policy;
        auto batch = [&](const char*, size_t, size_t width, Backend backend, auto operation) {
            result.pcm.batch(width, backend, player, dcf, operation);
        };
        auto local = [&](const char*, auto operation) {
            const auto begin = now_ns();
            operation();
            result.pcm_local_ns += now_ns() - begin;
        };
        result.output = execute_candidates(std::move(all), plan, profile, policy, dcf, &player, batch, local);
    }
    result.finished = now_ns();
    control.barrier(); // No worker opens a result while either party is still in PCM.
    return result;
}

vector<int> replay_block(const BlockPlan& block, const vector<int>& distances)
{
    vector<int> wires(block.real_size);
    std::iota(wires.begin(), wires.end(), block.real_begin);
    for (const auto& level : block.network.levels)
        for (const auto& pair : level)
            if (distances[wires[pair[0]]] > distances[wires[pair[1]]])
                std::swap(wires[pair[0]], wires[pair[1]]);
    vector<int> rows;
    for (int i = 0; i < block.keep; ++i)
        rows.push_back(wires.at(block.network.output_wires.at(i)));
    return rows;
}

uint64_t verify_layers(const Window& window, const vector<vector<int>>& levels,
        const BlockPlan& own, const vector<int>& distances, RealTwoPartyPlayer& player)
{
    if (window.layers.empty())
        return 0;
    octetStream outgoing, incoming;
    for (const auto& layer : window.layers)
        for (size_t i = 0; i < layer.bits.size(); ++i)
        {
            layer.bits[i].pack(outgoing);
            for (const auto& x : layer.touched[i])
                x.pack(outgoing);
        }
    player.exchange_concurrent(outgoing, incoming);
    vector<int> wires(own.real_size);
    std::iota(wires.begin(), wires.end(), own.real_begin);
    size_t layer_no = 0;
    uint64_t count = 0;
    for (const auto& indices : levels)
    {
        if (indices.empty())
            continue;
        const auto& layer = window.layers.at(layer_no++);
        uint64_t checksum = digest_seed;
        for (size_t i = 0; i < indices.size(); i += 2)
        {
            auto& left = wires[indices[i]];
            auto& right = wires[indices[i+1]];
            const bool swap = distances[left] > distances[right];
            if (swap)
                std::swap(left, right);
            for (size_t side = 0; side < 2; ++side)
            {
                const size_t slot = i + side;
                const int row = wires[indices[slot]];
                const auto bit = layer.bits[slot] + incoming.get<Ring>();
                const auto value = layer.touched[slot][0] + incoming.get<Ring>();
                const auto label = layer.touched[slot][1] + incoming.get<Ring>();
                for (const auto& item : {Ring(own.real_begin + indices[slot]), bit, value, label})
                    checksum = digest(checksum, item.get_limb(0));
                if (bit != Ring(int(swap)) || value != Ring(distances[row]) || label != Ring(row))
                    throw std::runtime_error("block layer comparison or SCS verification failed");
            }
            ++count;
        }
        std::cout << "PROCESS_LAYER window=formal layer=" << layer_no-1
                  << " pairs=" << indices.size()/2 << " checksum=" << checksum << " correctness=PASS\n";
    }
    if (!incoming.done() || count != window.block.comparisons)
        throw std::runtime_error("layer snapshot accounting failed");
    return count;
}

void verify_candidates(const vector<Pair>& candidates, const vector<int>& rows,
        const vector<int>& distances, RealTwoPartyPlayer& player)
{
    octetStream outgoing, incoming;
    for (const auto& candidate : candidates)
        for (const auto& value : candidate)
            value.pack(outgoing);
    player.exchange_concurrent(outgoing, incoming);
    for (size_t i = 0; i < rows.size(); ++i)
    {
        const auto distance = candidates.at(i)[0] + incoming.get<Ring>();
        const auto label = candidates.at(i)[1] + incoming.get<Ring>();
        if (distance != Ring(distances[rows[i]]) || label != Ring(rows[i]))
            throw std::runtime_error("local candidate verification failed");
    }
    if (!incoming.done())
        throw std::runtime_error("local verification payload mismatch");
}

void verify_pcm(const Window& window, const Plan& plan, const vector<int>& distances,
        int party, RealTwoPartyPlayer& player, const char* phase)
{
    vector<int> rows;
    for (const auto& block : plan.blocks.plan.blocks)
    {
        auto part = replay_block(block, distances);
        rows.insert(rows.end(), part.begin(), part.end());
    }
    const auto& output = window.output;
    auto rank = plan.terminal.initial_rank;
    const auto& matrix = plan.terminal.matrix_idx;
    for (size_t i = 0; i < matrix.size(); i += 2)
    {
        const int a = matrix[i], b = matrix[i+1];
        ++rank[distances[rows[a]] > distances[rows[b]] ? a : b];
    }
    vector<size_t> order(rows.size());
    std::iota(order.begin(), order.end(), 0);
    std::stable_sort(order.begin(), order.end(), [&](size_t a, size_t b) {
        return distances[rows[a]] < distances[rows[b]];
    });
    vector<int> mask(rows.size());
    vector<int> top, plain = distances;
    std::sort(plain.begin(), plain.end());
    for (int i = 0; i < plan.blocks.plan.k; ++i)
    {
        mask[order[i]] = 1;
        top.push_back(distances[rows[order[i]]]);
    }
    if (!std::equal(top.begin(), top.end(), plain.begin()) ||
            output.candidates.size() != rows.size() || output.rank.size() != rank.size())
        throw std::runtime_error("global Top-k shape/reference mismatch");
    octetStream outgoing, incoming;
    for (size_t i = 0; i < rows.size(); ++i)
    {
        output.candidates[i][0].pack(outgoing);
        output.candidates[i][1].pack(outgoing);
        (output.mask.empty() ? Ring(party) : output.mask.at(i)).pack(outgoing);
    }
    for (const auto& value : output.rank)
        value.pack(outgoing);
    player.exchange_concurrent(outgoing, incoming);
    uint64_t candidates = digest_seed, masks = digest_seed, ranks = digest_seed;
    for (size_t i = 0; i < rows.size(); ++i)
    {
        const auto distance = output.candidates[i][0] + incoming.get<Ring>();
        const auto label = output.candidates[i][1] + incoming.get<Ring>();
        const auto bit = (output.mask.empty() ? Ring(party) : output.mask[i]) + incoming.get<Ring>();
        if (distance != Ring(distances[rows[i]]) || label != Ring(rows[i]) || bit != Ring(mask[i]))
            throw std::runtime_error("global candidate order or PCM mask mismatch");
        candidates = digest(digest(candidates, distance.get_limb(0)), label.get_limb(0));
        masks = digest(masks, bit.get_limb(0));
    }
    for (size_t i = 0; i < rank.size(); ++i)
    {
        const auto value = output.rank[i] + incoming.get<Ring>();
        if (value != Ring(rank[i]))
            throw std::runtime_error("PCM rank mismatch");
        ranks = digest(ranks, value.get_limb(0));
    }
    if (!incoming.done())
        throw std::runtime_error("PCM verification payload mismatch");
    std::cout << "PROCESS_PCM window=" << phase << " correctness=PASS candidate_checksum=" << candidates
              << " candidate_share_checksum=" << share_digest(output.candidates) << " rank_checksum=" << ranks
              << " mask_checksum=" << masks << '\n';
}

void print_metrics(const char* phase, const char* step, const Metrics& metric)
{
    std::cout << "PROCESS_METRIC window=" << phase << " step=" << step
              << " sent_bytes=" << metric.bytes << " exchange_rounds=" << metric.actions/2
              << " logical_rounds=" << metric.rounds << " transport_actions=" << metric.actions
              << " dcf_calls=" << metric.evaluations << " comparisons=" << metric.comparisons
              << " communication_ms=" << metric.communication_ms << " dcf_eval_ms=" << metric.dcf_eval_ms
              << " dcf_correction_ms=" << metric.dcf_correction_ms << '\n';
}

void print_window(const char* name, const Window& window)
{
    std::cout << "PROCESS_WINDOW window=" << name << " release_ns=" << window.release
              << " started_ns=" << window.started << " block_finished_ns=" << window.block_finished
              << " candidates_ready_ns=" << window.candidates_ready << " pcm_started_ns=" << window.pcm_started
              << " finished_ns=" << window.finished << " candidate_local_ns=" << window.candidate_local_ns
              << " ipc_ns=" << window.ipc_ns << " ipc_wait_ns=" << window.ipc_wait_ns << " pcm_local_ns=" << window.pcm_local_ns
              << " candidate_share_checksum=" << share_digest(window.candidates) << '\n';
    for (size_t i = 0; i < window.inbox.size(); ++i)
        std::cout << "PROCESS_INBOX window=" << name << " block=" << i
                  << " share_checksum=" << share_digest(window.inbox[i]) << '\n';
    print_metrics(name, "block", window.block);
    print_metrics(name, "pcm", window.pcm);
}

int run(int argc, char** argv)
{
    if (argc < 13)
        throw std::invalid_argument("internal worker requires launcher arguments");
    const auto setup = now_ns();
    const int supervisor = positive(argv[1]);
    // Also clean up on an unexpected supervisor death.
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != supervisor)
        throw std::runtime_error("missing process supervisor");
    std::signal(SIGPIPE, SIG_IGN);
    const int party = std::stoi(argv[2]), block = std::stoi(argv[3]), cpu = std::stoi(argv[4]);
    const int port = positive(argv[5]), k = positive(argv[6]);
    const auto layout = explicit_layout(argv[7]);
    const string profile = argv[8], fixture_kind = argv[9], mode = argv[10];
    if ((party != 0 && party != 1) || block < 0 || size_t(block) >= layout.size() ||
            layout.size() < 2 || layout.size() > 4 || port % 2 || port > 65532 ||
            (fixture_kind != "unique" && fixture_kind != "ties") ||
            (mode != "validation" && mode != "performance") ||
            KonaTable3::active || KonaDealerDcf::active)
        throw std::invalid_argument("invalid component worker configuration");
    Control control{positive(argv[11]), positive(argv[12]), uint8_t(2*block + party)};
    vector<int> fds;
    for (int i = 13; i < argc; ++i)
        fds.push_back(positive(argv[i]));
    if (fds.size() != (block ? 1 : layout.size()-1))
        throw std::invalid_argument("invalid candidate pipe descriptors");
    bind_worker(party, block, cpu);
    const Policy policy;
    policy.threshold_for(profile);
    KonaBenchConfig::ScopedChunking chunks(false);
    const auto total = std::accumulate(layout.begin(), layout.end(), int64_t(0));
    if (total > INT_MAX)
        throw std::invalid_argument("layout too large");
    const auto plan = prepare(int(total), k, layout);
    const auto& own = plan.blocks.plan.blocks.at(block);
    const auto levels = local_levels(plan, block);
    const Fixture fixture(int(total), own, party, fixture_kind == "ties");
    Names names;
    Server::start_networking(names, party, 2, "127.0.0.1", port, Names::DEFAULT_PORT);
    RealTwoPartyPlayer player(names, 1-party, 0);
    KonaDcfCompare::Compare64<64> dcf(&player, party);
    dcf.enable_correction_timing();
    std::cout << std::fixed << std::setprecision(9)
              << "PROCESS_WORKER pid=" << getpid() << " party=" << party << " block=" << block
              << " cpu=" << sched_getcpu() << " core=" << KonaBenchAffinity::topology(cpu, "core_id")
              << " port=" << port << " setup_ns=" << now_ns()-setup
              << " fixture_checksum=" << fixture.distance_digest << " input_share_checksum=" << fixture.input_digest
              << " block_input_checksum=" << share_digest(fixture.shares)
              << " plan_comparisons=" << comparator_count(own.network) << std::endl;
    const auto warm = run_window(plan, fixture, block, profile, false, levels, fds, control, player, dcf);
    const auto trial = run_window(plan, fixture, block, profile, mode == "validation", levels, fds, control, player, dcf);
    print_window("warmup", warm);
    print_window("formal", trial);
    const auto rows = replay_block(own, fixture.distances);
    verify_candidates(warm.candidates, rows, fixture.distances, player);
    verify_candidates(trial.candidates, rows, fixture.distances, player);
    const auto checked = verify_layers(trial, levels, own, fixture.distances, player);
    if (!block)
    {
        verify_pcm(warm, plan, fixture.distances, party, player, "warmup");
        verify_pcm(trial, plan, fixture.distances, party, player, "formal");
    }
    std::cout << "PROCESS_CHECK correctness=PASS local_candidates=PASS layer_correctness="
              << (mode == "validation" ? "PASS" : "SKIPPED") << " checked_pairs=" << checked << std::endl;
    return 0;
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
