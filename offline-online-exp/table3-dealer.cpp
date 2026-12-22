#include "native-dcf-material.hpp"
#include "table3-extra-dealer.hpp"
#include "Machines/kona-bench-affinity.hpp"
#include "Machines/kona-cut-v3-selector.hpp"
#include "ConstantPP/data-loader.hpp"
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iostream>

namespace
{
using Ring = Z2<64>;
using Buffers = std::array<octetStream, 2>;
using Clock = std::chrono::steady_clock;
struct Fixture
{
    size_t n, d, k, classes;
    bool split_material;
};

Fixture read_fixture(const std::filesystem::path& path)
{
    size_t d, n, queries;
    std::ifstream metadata(path / "Knn-meta");
    if (!(metadata >> d >> n >> queries) || queries != 1)
        throw std::runtime_error("dealer requires a single-query fixture");
    if (n >= 6 && n <= 199 && d > 0 && d <= 10000)
        return {n, d, 5, 2, false};
    if (n == 16384 && d == 32)
        return {n, d, 20, 4, true};
    throw std::runtime_error("unsupported table fixture");
}

void append_shares(Buffers& buffers, Ring value, PRNG& random)
{
    const auto first = random.get<Ring>();
    first.pack(buffers[0]);
    (value - first).pack(buffers[1]);
}

void write(const std::filesystem::path& path, const octetStream& buffer)
{
    std::ofstream output(path, std::ios::binary);
    output.write(reinterpret_cast<const char*>(buffer.get_data()), buffer.get_length());
    output.close();
    if (!output)
        throw std::runtime_error("cannot write " + path.string());
}

std::vector<int> select_layout(size_t n, size_t k)
{
    using namespace KonaCutV3::Selector;
    const NetworkCost wan{20, 5000, KonaBenchConfig::WAN_THRESHOLD};
    auto scan = scan_depth_drops(n, k);
    auto chosen = select_candidates(scan, k, wan);
    return scan.layouts.at(chosen.selected).layout();
}

void generate(const std::string& scheme, const std::filesystem::path& root,
        const Fixture& fixture, PRNG& random)
{
    const auto& [n, d, k, classes, split_material] = fixture;
    const auto start = Clock::now();
    const bool sec = scheme == "secknn";
    const bool constantpp = scheme == "constantpp";
    const bool shao = scheme == "shao";
    size_t and_words = 0, and_gates = 0;
    size_t dcf = k * n - k * (k + 1) / 2;
    size_t mul = 4 * dcf + k * k + 4 * (k - 1);
    dcf += k * k + k - 1;
    if (scheme == "cut-v3")
    {
        const auto layout = select_layout(n, k);
        const auto plan = KonaCutV3::prepare(n, k, layout);
        const auto& terminal = plan.terminal;
        const auto cutoff = KonaBenchConfig::WAN_THRESHOLD;
        for (const auto& layer : plan.blocks.fused_block_levels)
            if (layer.size() / 2 > cutoff)
                throw std::runtime_error("dealer requires a DCF-only layout");
        if (terminal.matrix_comparators > cutoff || terminal.mask_comparators > cutoff)
            throw std::runtime_error("dealer terminal requires DCF");
        const size_t vote = terminal.candidate_count * (classes - 1);
        dcf = plan.blocks.plan.block_comparators + terminal.comparators + vote + classes - 1;
        const size_t winner_mul = classes == 4 ? 3 : 0;
        mul = 4 * plan.blocks.plan.block_comparators + (terminal.direct ? 0 : vote) + winner_mul;
        std::cout << "layout=" << KonaCutV3::layout_string(layout) << '\n'
                  << "DEALER_PLAN block_depth=" << plan.blocks.plan.block_depth
                  << " block_cmp=" << plan.blocks.plan.block_comparators
                  << " matrix_cmp=" << terminal.matrix_comparators
                  << " rank_cmp=" << terminal.mask_comparators
                  << " vote_cmp=" << vote + classes - 1
                  << " vote_mul=" << (terminal.direct ? 0 : vote) + winner_mul
                  << " candidates=" << terminal.candidate_count << '\n';
    }

    if (constantpp)
    {
        dcf = n * (n - 1) / 2 + n + k * (k - 1) + 2 * k;
        mul = k;
        std::cout << "DEALER_PLAN local_dcf_caches=1 shuffle_columns=2 square_pairs=" << n * d << '\n';
    }
    if (shao)
    {
        const auto plan = KonaCongRotatedMsbAdapter::prepare_plan(n, k);
        size_t pairs = 0;
        for (const auto& layer : plan.layers)
        {
            const auto width = layer.size() / 2;
            pairs += width;
            and_words += 187 * ((width + 63) / 64);
        }
        and_gates = 187 * pairs;
        dcf = 2 * classes * k + classes - 1;
        mul = 5 * pairs + classes * k + 4 * (classes - 1);
        std::cout << "DEALER_PLAN rmsb_pairs=" << pairs << " and_words=" << and_words
                  << " and_gates=" << and_gates << " nhss_lambda=" << KonaTable3::nhss_lambda << '\n';
    }

    Buffers payload;
    const auto plan_end = Clock::now();
    for (auto& out : payload)
    {
        out.reserve(16 + dcf * KonaDealerDcf::record_bytes + mul * 24);
        out.store_int(dcf, 8);
        out.store_int(mul, 8);
    }
    for (size_t i = 0; i < dcf; ++i)
    {
        const auto keys = KonaDealerDcf::generate(random);
        for (int party = 0; party < 2; ++party)
            KonaDealerDcf::pack(payload[party], keys[party]);
    }
    const auto after_dcf = Clock::now();
    for (size_t i = 0; i < mul; ++i)
    {
        const auto a = random.get<Ring>(), b = random.get<Ring>();
        append_shares(payload, a, random);
        append_shares(payload, b, random);
        append_shares(payload, a * b, random);
    }
    const auto after_mul = Clock::now();
    const auto cmp_frame_bytes = payload[0].get_length();
    Buffers distance_buffers;
    auto& distance_payload = split_material ? distance_buffers : payload;
    octetStream input_masks;
    double nhss_key_ms = 0, and_ms = 0, shuffle_ms = 0, secmax_cache_ms = 0;
    if (constantpp)
    {
        const auto start_shuffle = Clock::now();
        const auto shuffle = ConstantPP::dealer_generate_shuffle_material(n, 2, random);
        for (int party = 0; party < 2; ++party)
            KonaTable3::pack_shuffle(distance_payload[party], shuffle.party[party]);
        const auto start_cache = Clock::now();
        shuffle_ms = std::chrono::duration<double, std::milli>(start_cache - start_shuffle).count();
        const auto cache = KonaDealerDcf::generate(random);
        const auto threshold = cache[0].mask_share + cache[1].mask_share;
        for (int party = 0; party < 2; ++party)
        {
            KonaDealerDcf::pack(distance_payload[party], cache[party]);
            threshold.pack(distance_payload[party]);
        }
        secmax_cache_ms = std::chrono::duration<double, std::milli>(Clock::now() - start_cache).count();
    }
    if (shao)
    {
        const auto start_key = Clock::now();
        KonaTable3::NhssRandom rng(random);
        const auto keys = KonaNhss::keygen_with_random(KonaTable3::nhss_lambda, rng);
        KonaTable3::pack_public(input_masks, keys.pub);
        KonaTable3::pack_integer(input_masks, keys.sec.e, KonaTable3::nhss_mod_bytes);
        for (auto& out : distance_payload)
            KonaTable3::pack_public(out, keys.pub);
        const auto start_and = Clock::now();
        nhss_key_ms = std::chrono::duration<double, std::milli>(start_and - start_key).count();
        KonaTable3::generate_and(distance_payload, and_words, random);
        and_ms = std::chrono::duration<double, std::milli>(Clock::now() - start_and).count();
    }
    else if (sec || constantpp)
    {
        for (size_t i = 0; i < n * d; ++i)
        {
            const auto mask = random.get<Ring>();
            append_shares(distance_payload, mask, random);
            append_shares(distance_payload, mask * mask, random);
        }
    }
    else
    {
        std::vector<Ring> query_masks(d);
        for (auto& mask : query_masks)
        {
            mask = random.get<Ring>();
            append_shares(distance_payload, mask, random);
        }
        for (size_t row = 0; row < n; ++row)
            for (const auto& query_mask : query_masks)
            {
                const auto mask = random.get<Ring>();
                const auto delta = mask - query_mask;
                mask.pack(input_masks);
                append_shares(distance_payload, mask, random);
                append_shares(distance_payload, delta * delta, random);
            }
        for (const auto& mask : query_masks)
            mask.pack(input_masks);
    }
    const auto after_distance = Clock::now();
    for (int party = 0; party < 2; ++party)
    {
        write(root / ("material-" + std::to_string(party)), payload[party]);
        if (split_material)
            write(root / ("distance-" + std::to_string(party)), distance_buffers[party]);
    }
    if (input_masks.get_length())
        write(root / "input-masks", input_masks);
    const auto end = Clock::now();
    const auto elapsed = [](auto a, auto b) {
        return std::chrono::duration<double, std::milli>(b - a).count();
    };
    const auto distance_bytes = split_material ? distance_buffers[0].get_length() :
            payload[0].get_length() - cmp_frame_bytes;
    std::cout << "DEALER_GENERATED dcf=" << dcf << " mul=" << mul << " and=" << and_gates << " and_words=" << and_words
              << " nhss_key_ms=" << nhss_key_ms << " and_ms=" << and_ms
              << " shuffle_ms=" << shuffle_ms << " secmax_cache_ms=" << secmax_cache_ms
              << " bytes_per_party=" << cmp_frame_bytes + distance_bytes
              << " cmp_payload_bytes_per_party=" << cmp_frame_bytes - 16
              << " distance_payload_bytes_per_party=" << distance_bytes
              << " plan_ms=" << elapsed(start, plan_end)
              << " dcf_ms=" << elapsed(plan_end, after_dcf)
              << " input_holder_mask_bytes=" << input_masks.get_length()
              << " dcf_and_plan_ms=" << elapsed(start, after_dcf)
              << " mul_ms=" << elapsed(after_dcf, after_mul)
              << " distance_ms=" << elapsed(after_mul, after_distance)
              << " staging_ms=" << elapsed(after_distance, end)
              << " generation_ms=" << elapsed(start, end) << '\n';
}

void prepare_client_inputs(const std::string& scheme, const std::filesystem::path& root,
        const std::string& dataset, const Fixture& fixture, PRNG& random)
{
    const auto& [n, d, k, classes, split_material] = fixture;
    const auto data = ConstantPP::load_constantpp_dataset(dataset);
    if (data.database.size() != n || data.num_features != d ||
            data.query.size() != d || data.labels.size() != n)
        throw std::runtime_error("dataset disagrees with dealer fixture");
    Buffers payload;
    const bool shao = scheme == "shao";
    const auto begin = Clock::now();
    auto training_done = begin;
    if (shao)
    {
        std::ifstream key_file(root / "input-masks", std::ios::binary);
        octetStream encoded;
        constexpr size_t key_bytes = 6 * KonaTable3::nhss_mod_bytes;
        if (!key_file.read(reinterpret_cast<char*>(encoded.append(key_bytes)), key_bytes) ||
                key_file.peek() != std::char_traits<char>::eof())
            throw std::runtime_error("invalid NHSS input-holder material");
        const auto pub = KonaTable3::load_public(encoded);
        const KonaNhss::SecretKey sk{KonaTable3::load_integer(encoded, KonaTable3::nhss_mod_bytes)};
        KonaTable3::NhssRandom rng(random);
        for (const auto& row : data.database)
            for (auto coordinate : row)
            {
                const auto shared = KonaNhss::share_data(coordinate, sk, rng);
                for (int party = 0; party < 2; ++party)
                    KonaTable3::pack_data(payload[party], shared.party[party]);
            }
        training_done = Clock::now();
        for (auto coordinate : data.query)
        {
            const auto shared = KonaNhss::share_query(coordinate, pub, rng);
            for (int party = 0; party < 2; ++party)
                KonaTable3::pack_query(payload[party], shared.party[party]);
        }
    }
    else
    {
        const bool additive = scheme == "secknn" || scheme == "constantpp";
        std::ifstream masks;
        if (!additive)
            masks.open(root / "input-masks", std::ios::binary);
        const auto coordinate = [&](uint64_t value) {
            if (additive)
                append_shares(payload, Ring(value), random);
            else
            {
                uint64_t mask;
                if (!masks.read(reinterpret_cast<char*>(&mask), sizeof(mask)))
                    throw std::runtime_error("missing input-holder mask");
                const auto masked = Ring(value) + Ring(mask);
                masked.pack(payload[0]);
                masked.pack(payload[1]);
            }
        };
        for (const auto& row : data.database)
            for (auto value : row)
                coordinate(value);
        training_done = Clock::now();
        for (auto value : data.query)
            coordinate(value);
        if (!additive && masks.peek() != std::char_traits<char>::eof())
            throw std::runtime_error("extra input-holder masks");
    }
    const auto query_done = Clock::now();
    std::cout << "CLIENT_ENCODING train_ms="
              << std::chrono::duration<double, std::milli>(training_done - begin).count()
              << " query_ms="
              << std::chrono::duration<double, std::milli>(query_done - training_done).count() << '\n';
    for (auto label : data.labels)
        append_shares(payload, Ring(label), random);
    for (int party = 0; party < 2; ++party)
        write(root / ("input-" + std::to_string(party)), payload[party]);

    std::vector<std::pair<uint64_t, uint64_t>> order;
    for (size_t i = 0; i < n; ++i)
    {
        Ring distance(0);
        for (size_t j = 0; j < d; ++j)
        {
            const auto difference = Ring(data.database[i][j]) - Ring(data.query[j]);
            distance += difference * difference;
        }
        if (distance.get_bit(63) || data.labels[i] >= classes)
            throw std::runtime_error("fixture exceeds signed distance or label range");
        order.emplace_back(distance.get_limb(0), data.labels[i]);
    }
    std::sort(order.begin(), order.end());
    if (order[k - 1].first == order[k].first)
        throw std::runtime_error("table reference requires a unique kth boundary");
    std::vector<size_t> votes(classes, 0);
    for (size_t i = 0; i < k; ++i)
        ++votes[order[i].second];
    const auto winner = std::max_element(votes.begin(), votes.end()) - votes.begin();
    std::cout << "CLIENT_REFERENCE expected_label=" << winner
              << " true_label=" << data.query_label << '\n';
}
}

int main(int argc, char** argv)
{
    try
    {
        if (argc != 5)
            throw std::runtime_error("usage: table3-dealer generate|input scheme temporary-directory dataset");
        KonaBenchAffinity::bind_fixed_cpu(0);
        if (sodium_init() < 0)
            throw std::runtime_error("libsodium initialization failed");
        const std::string mode = argv[1], scheme = argv[2];
        if (scheme != "secknn" && scheme != "kona" && scheme != "cut-v3" &&
                scheme != "constantpp" && scheme != "shao")
            throw std::runtime_error("unsupported dealer scheme");
        const auto fixture = read_fixture(argv[4]);
        if (fixture.split_material && scheme != "cut-v3")
            throw std::runtime_error("Table 4 supports cut-v3 only");
        SeededPRNG random;
        if (mode == "generate")
            generate(scheme, argv[3], fixture, random);
        else if (mode == "input")
            prepare_client_inputs(scheme, argv[3], argv[4], fixture, random);
        else
            throw std::runtime_error("unknown Table 3 stage");
        return 0;
    }
    catch (const std::exception& error)
    {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
