// Single-process trusted-dealer model for Tables 3 and 4.
// Generate both parties' actual shares in memory, without network or input data.
#include <algorithm>
#include <array>
#include <chrono>
#include <iomanip>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>

#include <sodium.h>

#include "Machines/kona-bench-affinity.hpp"
#include "Machines/kona-cut-v3-selector.hpp"
#include "Math/BitVec.h"
#include "Protocols/SemiShare.h"
#include "Protocols/fake-stuff.hpp"
#include "vendor/ezpc-dcf/dcf.h"

// EzPC's standalone GroupElement defaults to this ring width.
int32_t bitlength = 64;

namespace
{
using Ring = Z2<64>;
using PackedBits = BitVec;
using Payloads = std::array<octetStream, 2>;
using Clock = std::chrono::steady_clock;
using DealerPrng = ::PRNG;
constexpr int dcf_bits = 64;
constexpr size_t aes_block_bytes = 16;
constexpr size_t dcf_record_bytes = (dcf_bits + 1) * (aes_block_bytes + 8) + 8;

template<class Value>
std::array<SemiShare<Value>, 2> share(const Value& value, DealerPrng& random)
{
    std::array<SemiShare<Value>, 2> shares;
    // The same share construction used by DealerPrep::buffer_triples().
    make_share(shares.data(), value, shares.size(), 0, random);
    return shares;
}

template<class Value>
void append_shares(Payloads& payloads, const std::array<SemiShare<Value>, 2>& shares)
{
    for (size_t party = 0; party < payloads.size(); ++party)
        shares[party].pack(payloads[party]);
}

template<class Value>
void append_shares(Payloads& payloads, const Value& value, DealerPrng& random)
{
    append_shares(payloads, share(value, random));
}

void generate_secknn_distance(size_t coordinates, DealerPrng& random, Payloads& payloads)
{
    for (size_t i = 0; i < coordinates; ++i)
    {
        const auto mask = random.get<Ring>();
        append_shares(payloads, mask, random);
        append_shares(payloads, mask * mask, random);
    }
}

void generate_euclidean_distance(size_t n, size_t d, DealerPrng& random, Payloads& payloads)
{
    std::vector<Ring> query_masks(d);
    for (auto& mask : query_masks)
    {
        mask = random.get<Ring>();
        append_shares(payloads, mask, random);
    }
    for (size_t i = 0; i < n; ++i)
        for (const auto& query_mask : query_masks)
        {
            const auto train_mask = random.get<Ring>();
            const auto difference = train_mask - query_mask;
            append_shares(payloads, train_mask, random);
            append_shares(payloads, difference * difference, random);
        }
}

void generate_mul_triples(size_t count, DealerPrng& random, Payloads& payloads)
{
    for (size_t i = 0; i < count; ++i)
    {
        const auto a = random.get<Ring>();
        const auto b = random.get<Ring>();
        append_shares(payloads, a, random);
        append_shares(payloads, b, random);
        append_shares(payloads, a * b, random);
    }
}

void generate_and_triples(size_t gates, DealerPrng& random, Payloads& payloads)
{
    // BitVec uses XOR for sharing and multiplication is bitwise AND.
    // Only the final partial word needs a reduced serialization width.
    while (gates)
    {
        const int active = std::min<size_t>(gates, PackedBits::n_bits);
        const auto a = random.get<PackedBits>();
        const auto b = random.get<PackedBits>();
        for (const auto& component : {a, b, a * b})
        {
            const auto shares = share(component, random);
            for (int party = 0; party < 2; ++party)
                shares[party].pack(payloads[party], active);
        }
        gates -= active;
    }
}

struct EzpcKeyPair
{
    std::pair<DCFKeyPack, DCFKeyPack> keys;

    explicit EzpcKeyPair(uint64_t alpha) :
        keys(keyGenDCF(dcf_bits, dcf_bits, GroupElement(alpha, dcf_bits),
                       GroupElement(1, dcf_bits)))
    {
    }
    EzpcKeyPair(const EzpcKeyPair&) = delete;
    EzpcKeyPair& operator=(const EzpcKeyPair&) = delete;
    ~EzpcKeyPair() { freeDCFKeyPackPair(keys); }
};

// A record starts with one mask share. The AES blocks and 64-bit
// correction values follow in the order consumed by EzPC.
void append_dcf_record(octetStream& out, const DCFKeyPack& key, const Ring& mask_share)
{
    mask_share.pack(out);
    for (int i = 0; i <= dcf_bits; ++i)
        out.append(key.k[i].data(), aes_block_bytes);
    Ring(key.g[0].value).pack(out);
    for (int i = 0; i < dcf_bits; ++i)
        Ring(key.v[i].value).pack(out);
}

void generate_dcf_record(const Ring& mask, DealerPrng& random, Payloads& payloads)
{
    const auto shares = share(mask, random);
    EzpcKeyPair pair(mask.get_limb(0));
    append_dcf_record(payloads[0], pair.keys.first, shares[0]);
    append_dcf_record(payloads[1], pair.keys.second, shares[1]);
}

void generate_dcf_material(size_t count, DealerPrng& random, Payloads& payloads)
{
    for (auto& payload : payloads)
        payload.reserve(count * dcf_record_bytes);
    for (size_t i = 0; i < count; ++i)
        generate_dcf_record(random.get<Ring>(), random, payloads);
}

void seed_ezpc()
{
    osuCrypto::block seed;
    randombytes_buf(seed.data(), aes_block_bytes);
    prng.SetSeed(seed);
    sodium_memzero(seed.data(), aes_block_bytes);
}

struct Inventory
{
    const char* scheme;
    size_t n, d, k, classes;
    bool square_distance;
    size_t topk_dcf, vote_dcf, topk_mul, vote_mul;
};

Inventory arcene_baseline(bool secknn)
{
    constexpr size_t n = 199, d = 10000, k = 5, classes = 2;
    // Both recorded baselines perform k successive Top-1 selections.
    const size_t topk = k * n - k * (k + 1) / 2;
    return {secknn ? "secknn" : "kona", n, d, k, classes, secknn,
        topk, k * k + k - 1, 4 * topk, k * k + 4 * (k - 1)};
}

Inventory cut_v3_wan(int n, size_t d, int k, size_t classes)
{
    namespace Selector = KonaCutV3::Selector;
    const Selector::NetworkCost network{20, 5000, KonaBenchConfig::WAN_THRESHOLD};
    const auto scan = Selector::scan_depth_drops(n, k);
    const auto choice = Selector::select_candidates(scan, k, network);
    const auto layout = scan.layouts.at(choice.selected).layout();
    const auto plan = KonaCutV3::prepare(n, k, layout);
    const auto& terminal = plan.terminal;
    const auto vote_predicates = terminal.candidate_count * (classes - 1);

    // The table's two WAN graphs have no PCR calls. Reject a changed graph
    // until its batch-specific AND and B2A inventory is added.
    for (const auto& level : plan.blocks.fused_block_levels)
        if (level.size() / 2 > network.threshold)
            throw std::invalid_argument("table layout has an unaccounted PCR block batch");
    if (terminal.matrix_comparators > network.threshold ||
            terminal.mask_comparators > network.threshold)
        throw std::invalid_argument("table layout has an unaccounted PCR terminal batch");

    // The optimized vote has zero winner MUL for two classes and three for
    // four classes. Only these two public label domains are used in the tables.
    if (classes != 2 && classes != 4)
        throw std::invalid_argument("table vote requires two or four classes");
    const size_t vote_mul = (terminal.direct ? 0 : vote_predicates) +
            (classes == 4 ? 3 : 0);
    std::cout << "layout=" << KonaCutV3::layout_string(layout)
              << " wan_threshold=" << network.threshold << '\n';
    return {"cut-v3", size_t(n), d, size_t(k), classes, false,
        plan.blocks.plan.block_comparators + terminal.comparators,
        vote_predicates + classes - 1, 4 * plan.blocks.plan.block_comparators, vote_mul};
}

template<class Operation>
void measure(const char* material, size_t items, size_t expected_bytes, DealerPrng& random,
        Operation operation)
{
    Payloads payloads;
    const auto start = Clock::now();
    operation(random, payloads);
    const auto stop = Clock::now();
    if (payloads[0].get_length() != expected_bytes ||
            payloads[1].get_length() != expected_bytes)
        throw std::logic_error("unexpected serialized material length");
    std::cout << "MATERIAL name=" << material << " status=measured"
              << " items=" << items
              << " production_ms=" << std::chrono::duration<double, std::milli>(stop - start).count()
              << " P0_payload_bytes=" << payloads[0].get_length()
              << " P1_payload_bytes=" << payloads[1].get_length() << '\n';
}

Ring reconstruct_ring(Payloads& payloads)
{
    return payloads[0].get<Ring>() + payloads[1].get<Ring>();
}

struct DecodedDcfRecord
{
    Ring mask_share;
    std::array<osuCrypto::block, dcf_bits + 1> seeds;
    GroupElement final_correction;
    std::array<GroupElement, dcf_bits> corrections;

    explicit DecodedDcfRecord(octetStream& input) : mask_share(input.get<Ring>())
    {
        for (auto& seed : seeds)
            input.consume(seed.data(), aes_block_bytes);
        final_correction = GroupElement(input.get<Ring>().get_limb(0), dcf_bits);
        for (auto& correction : corrections)
            correction = GroupElement(input.get<Ring>().get_limb(0), dcf_bits);
    }

    uint64_t evaluate(int party, uint64_t input)
    {
        const DCFKeyPack key(dcf_bits, dcf_bits, 1, seeds.data(),
                             &final_correction, corrections.data());
        GroupElement result(0, dcf_bits);
        evalDCF(party, &result, GroupElement(input, dcf_bits), key);
        return result.value;
    }
};

void test_dcf(DealerPrng& random)
{
    constexpr uint64_t sign_bit = uint64_t(1) << 63;
    constexpr uint64_t max_value = std::numeric_limits<uint64_t>::max();
    const std::array<uint64_t, 8> alpha_values{0, 1, sign_bit - 1, sign_bit,
        sign_bit + 1, max_value, random.get_word(), random.get_word()};
    for (const auto alpha : alpha_values)
    {
        Payloads payloads;
        generate_dcf_record(Ring(alpha), random, payloads);
        DecodedDcfRecord p0(payloads[0]), p1(payloads[1]);
        if (!payloads[0].done() || !payloads[1].done() ||
                p0.mask_share + p1.mask_share != Ring(alpha))
            throw std::logic_error("DCF record or mask reconstruction failed");
        const std::array<uint64_t, 8> inputs{0, 1, sign_bit, max_value,
            alpha - 1, alpha, alpha + 1, random.get_word()};
        auto reconstructed = [&](uint64_t input) {
            return p0.evaluate(0, input) + p1.evaluate(1, input);
        };
        for (const auto input : inputs)
        {
            if (reconstructed(input) != uint64_t(input < alpha))
                throw std::logic_error("EzPC strict predicate reconstruction failed");
            // Check the signed masked-comparison result, including wrap and ties.
            const auto shifted = input ^ sign_bit;
            const auto left = p0.evaluate(0, input) - p0.evaluate(0, shifted);
            const auto right = p1.evaluate(1, input) - p1.evaluate(1, shifted) + (input >> 63);
            if (left + right != (input - alpha) >> 63)
                throw std::logic_error("masked DCF comparison reconstruction failed");
        }
    }
}

void self_test(DealerPrng& random)
{
    Payloads square, euclidean, mul, boolean;
    generate_secknn_distance(11, random, square);
    for (int i = 0; i < 11; ++i)
    {
        const auto mask = reconstruct_ring(square);
        if (reconstruct_ring(square) != mask * mask)
            throw std::logic_error("square reconstruction failed");
    }

    generate_euclidean_distance(3, 4, random, euclidean);
    std::array<Ring, 4> query;
    for (auto& mask : query)
        mask = reconstruct_ring(euclidean);
    for (int i = 0; i < 3; ++i)
        for (const auto& mask : query)
        {
            const auto difference = reconstruct_ring(euclidean) - mask;
            if (reconstruct_ring(euclidean) != difference * difference)
                throw std::logic_error("Euclidean reconstruction failed");
        }

    generate_mul_triples(9, random, mul);
    for (int i = 0; i < 9; ++i)
    {
        const auto a = reconstruct_ring(mul);
        const auto b = reconstruct_ring(mul);
        if (reconstruct_ring(mul) != a * b)
            throw std::logic_error("MUL reconstruction failed");
    }

    generate_and_triples(77, random, boolean);
    for (int active : {64, 13})
    {
        auto read_bits = [&] {
            return PackedBits::unpack_new(boolean[0], active) +
                    PackedBits::unpack_new(boolean[1], active);
        };
        const auto a = read_bits();
        const auto b = read_bits();
        if (read_bits() != a * b)
            throw std::logic_error("AND reconstruction failed");
    }
    for (const auto* payloads : {&square, &euclidean, &mul, &boolean})
        for (const auto& payload : *payloads)
            if (!payload.done())
                throw std::logic_error("self-test did not consume the full fixture");
    test_dcf(random);
    std::cout << "self_test=PASS\n";
}

void run(const Inventory& inventory, DealerPrng& random)
{
    const size_t coordinates = inventory.n * inventory.d;
    std::cout << "scheme=" << inventory.scheme << " N=" << inventory.n
              << " d=" << inventory.d << " k=" << inventory.k
              << " classes=" << inventory.classes
              << " scope=dealer-generation-and-memory-packing"
              << " network_transmitted_bytes=0 network_rounds=0\n";
    std::cout << "dcf_backend=ezpc_dcf_64x64_v1"
              << " dcf_record_bytes_per_party=" << dcf_record_bytes << '\n';
    if (inventory.square_distance)
        measure("distance-square", coordinates, 16 * coordinates, random,
                [&](auto& rng, auto& payloads) { generate_secknn_distance(coordinates, rng, payloads); });
    else
        measure("distance-euclidean", coordinates, 16 * coordinates + 8 * inventory.d, random,
                [&](auto& rng, auto& payloads) {
                    generate_euclidean_distance(inventory.n, inventory.d, rng, payloads);
                });
    measure("topk-mul", inventory.topk_mul, 24 * inventory.topk_mul, random,
            [&](auto& rng, auto& payloads) { generate_mul_triples(inventory.topk_mul, rng, payloads); });
    measure("vote-mul", inventory.vote_mul, 24 * inventory.vote_mul, random,
            [&](auto& rng, auto& payloads) { generate_mul_triples(inventory.vote_mul, rng, payloads); });
    measure("topk-dcf", inventory.topk_dcf, dcf_record_bytes * inventory.topk_dcf, random,
            [&](auto& rng, auto& payloads) { generate_dcf_material(inventory.topk_dcf, rng, payloads); });
    measure("vote-dcf", inventory.vote_dcf, dcf_record_bytes * inventory.vote_dcf, random,
            [&](auto& rng, auto& payloads) { generate_dcf_material(inventory.vote_dcf, rng, payloads); });
    std::cout << "MATERIAL name=and status=not_required items=0\n"
              << "offline_material_inventory_status=measured\n";
}
} // namespace

int main(int argc, char** argv)
{
    try
    {
        if (argc != 2)
            throw std::invalid_argument("usage: dealer-material-bench "
                    "secknn-arcene|kona-arcene|cut-v3-arcene|cut-v3-table4|--self-test");
        KonaBenchAffinity::bind_fixed_cpu(0);
        if (sodium_init() < 0)
            throw std::runtime_error("libsodium initialization failed");
        ::SeededPRNG random;
        seed_ezpc();
        std::cout << std::fixed << std::setprecision(6);
        const std::string scenario(argv[1]);
        if (scenario == "--self-test")
            self_test(random);
        else if (scenario == "secknn-arcene" || scenario == "kona-arcene")
            run(arcene_baseline(scenario == "secknn-arcene"), random);
        else if (scenario == "cut-v3-arcene")
            run(cut_v3_wan(199, 10000, 5, 2), random);
        else if (scenario == "cut-v3-table4")
            run(cut_v3_wan(16384, 32, 20, 4), random);
        else
            throw std::invalid_argument("unknown dealer benchmark scenario: " + scenario);
        return 0;
    }
    catch (const std::exception& e)
    {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
