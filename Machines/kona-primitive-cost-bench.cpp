// Local costs only. The test inputs and all work buffers are prepared before timing.
#include "kona-bench-affinity.hpp"
#include "Math/Z2k.hpp"
#include "Tools/random.h"

#include <array>
#include <chrono>
#include <cstdint>
#include <iomanip>
#include <limits>
#include <random>
#include <tuple>
#include <vector>

namespace {
using Clock = std::chrono::steady_clock;
using Ring = Z2<64>;
using Seed = std::array<octet, 16>;

enum class Op { xor1, xor64, and1, and64, add, sub, mul, ext, g, conv, encode };

struct Operation
{
    Op code;
    const char* name;
    unsigned bits;
};

constexpr Operation operations[] = {
    {Op::xor1, "xor1", 1}, {Op::xor64, "xor64", 64},
    {Op::and1, "and1", 1}, {Op::and64, "and64", 64},
    {Op::add, "add", 64}, {Op::sub, "sub", 64}, {Op::mul, "mul", 64},
    {Op::ext, "ext", 1}, {Op::g, "g", 258}, {Op::conv, "conv", 64},
    {Op::encode, "seed_encode", 128}
};

Seed encode_seed(uint64_t x)
{
    // Same zero-extended big-endian encoding as Compare64::seed_from_u64.
    Seed out{};
    for (int i = 15; i >= 8; --i)
    {
        out[i] = octet(x);
        x >>= 8;
    }
    return out;
}

struct Inputs
{
    std::vector<uint64_t> a, b;
    std::vector<uint8_t> bit_a, bit_b;
    std::vector<Ring> ring_a, ring_b;
    std::vector<unsigned> index;
    std::vector<Seed> seeds;

    explicit Inputs(size_t width) : a(width), b(width), bit_a(width), bit_b(width),
        ring_a(width), ring_b(width), index(width), seeds(width)
    {
        std::mt19937_64 rng(20261107);
        for (size_t i = 0; i < width; ++i)
        {
            a[i] = rng();
            b[i] = rng();
            bit_a[i] = a[i] & 1;
            bit_b[i] = b[i] & 1;
            ring_a[i] = Ring(static_cast<mp_limb_t>(a[i]));
            ring_b[i] = Ring(static_cast<mp_limb_t>(b[i]));
            index[i] = rng() % 64;
            seeds[i] = encode_seed(rng());
        }
    }
};

struct Branches
{
    uint8_t t0;
    uint64_t v0, s0;
    uint8_t t1;
    uint64_t v1, s1;
};

template<Op op>
auto kernel(PRNG& prng, const Seed& seed)
{
    prng.SetSeed(seed.data());
    if constexpr (op == Op::g)
        return Branches{uint8_t(prng.get_uchar() & 1), prng.get_word(), prng.get_word(),
                        uint8_t(prng.get_uchar() & 1), prng.get_word(), prng.get_word()};
    else
        return uint64_t(prng.get_word());
}

uint64_t digest(uint64_t x) { return x; }
uint64_t digest(const Ring& x) { return x.get_limb(0); }
uint64_t digest(const Branches& x)
{
    return x.v0 + 3 * x.s0 + 5 * x.v1 + 7 * x.s1 + 11 * x.t0 + 13 * x.t1;
}
uint64_t digest(const Seed& x)
{
    uint64_t sum = 0;
    for (auto byte : x)
        sum = sum * 257 + byte;
    return sum;
}

template<class T, class Independent, class Dependent>
void measure(const Operation& op, bool chain, size_t width, int warmups, int trials,
        double target_ns, T initial, Independent independent, Dependent dependent)
{
    std::cout << "CONDITION operation=" << op.name << " mode=" << (chain ? "chain" : "batch")
              << " width=" << width << std::endl;
    std::vector<T> out(width);
    auto sample = [&](uint64_t repeats) {
        T state = initial;
        const auto start = Clock::now();
        for (uint64_t rep = 0; rep < repeats; ++rep)
        {
            if (chain)
            {
                for (size_t i = 0; i < width; ++i)
                    state = dependent(state, i);
            }
            else
            {
                for (size_t i = 0; i < width; ++i)
                    out[i] = independent(i);
                // Keep every sweep observable without obstructing SIMD within the sweep.
                asm volatile("" : : "r"(out.data()) : "memory");
            }
        }
        // Keep the serial chain inside the timed interval, including when
        // calibration and warmup callers discard the returned checksum.
        if (chain)
            asm volatile("" : : "m"(state) : "memory");
        const double elapsed = std::chrono::duration<double, std::nano>(
                Clock::now() - start).count();
        uint64_t checksum = 0;
        if (chain)
            checksum = digest(state);
        else
            for (const auto& value : out)
                checksum = 131 * checksum + digest(value);
        return std::make_pair(elapsed, checksum);
    };

    uint64_t repeats = 1;
    while (sample(repeats).first < target_ns)
    {
        if (repeats > std::numeric_limits<uint64_t>::max() / width / 2)
            throw std::runtime_error("repeat count overflow");
        repeats *= 2;
    }
    for (int i = 0; i < warmups; ++i)
        sample(repeats);
    for (int i = 1; i <= trials; ++i)
    {
        auto [ns, checksum] = sample(repeats);
        while (ns < target_ns)
        {
            if (repeats > std::numeric_limits<uint64_t>::max() / width / 2)
                throw std::runtime_error("repeat count overflow");
            repeats *= 2;
            std::tie(ns, checksum) = sample(repeats);
        }
        const double ns_per_op = ns / (repeats * width);
        std::cout << "PRIMITIVE " << op.name << ',' << (chain ? "chain" : "batch")
                  << ',' << width << ',' << op.bits << ',' << i << ',' << repeats
                  << ',' << ns << ',' << ns_per_op << ',' << ns_per_op / op.bits
                  << ',' << checksum << '\n';
    }
}

template<Op op, class T>
T binary(T lhs, T rhs)
{
    if constexpr (op == Op::xor1 || op == Op::xor64)
        return lhs ^ rhs;
    else if constexpr (op == Op::and1 || op == Op::and64)
        return lhs & rhs;
    else if constexpr (op == Op::add)
        return lhs + rhs;
    else if constexpr (op == Op::sub)
        return lhs - rhs;
    else
        return lhs * rhs;
}

template<Op op>
void run(const Operation& info, const Inputs& in, bool chain, int warmups, int trials,
        double target_ns)
{
    const auto width = in.a.size();
    auto bench = [&](auto initial, auto independent, auto dependent) {
        measure(info, chain, width, warmups, trials, target_ns, initial, independent, dependent);
    };
    auto bench_binary = [&](const auto& a, const auto& b) {
        bench(a[0], [&](size_t i) { return binary<op>(a[i], b[i]); },
                [&](auto state, size_t i) {
                    auto result = binary<op>(state, b[i]);
                    // Prevent reassociation/vector reduction of the serial chain.
                    asm volatile("" : "+g"(result));
                    return result;
                });
    };

    if constexpr (op == Op::xor1 || op == Op::and1)
        bench_binary(in.bit_a, in.bit_b);
    else if constexpr (op == Op::xor64 || op == Op::and64)
        bench_binary(in.a, in.b);
    else if constexpr (op == Op::add || op == Op::sub || op == Op::mul)
        bench_binary(in.ring_a, in.ring_b);
    else if constexpr (op == Op::ext)
        bench(uint8_t(0), [&](size_t i) { return uint8_t(in.ring_a[i].get_bit(in.index[i])); },
                [&](uint8_t state, size_t i) {
                    return uint8_t(in.ring_a[i].get_bit(in.index[i] ^ state));
                });
    else if constexpr (op == Op::encode)
        bench(in.seeds[0], [&](size_t i) { return encode_seed(in.a[i]); },
                [&](const Seed& state, size_t i) {
                    auto result = encode_seed(in.a[i] ^ state.back());
                    // Feedback uses one byte. Keep the complete encoding live.
                    asm volatile("" : : "m"(result));
                    return result;
                });
    else
    {
        PRNG prng;
        using Result = decltype(kernel<op>(prng, in.seeds[0]));
        bench(Result{}, [&](size_t i) { return kernel<op>(prng, in.seeds[i]); },
                [&](const Result& state, size_t i) {
                    Seed seed = in.seeds[i];
                    // Feed a prior output byte into an already encoded seed.
                    if constexpr (op == Op::g)
                        seed.back() ^= octet(state.s1);
                    else
                        seed.back() ^= octet(state);
                    auto result = kernel<op>(prng, seed);
                    if constexpr (op == Op::g)
                        asm volatile("" : : "r"(result.t0), "r"(result.v0), "r"(result.s0),
                                "r"(result.t1), "r"(result.v1), "r"(result.s1));
                    return result;
                });
    }
}

int integer(const char* arg)
{
    size_t used = 0;
    int result = std::stoi(arg, &used);
    if (arg[used] != '\0')
        throw std::invalid_argument("expected an integer");
    return result;
}
} // namespace

int main(int argc, char** argv)
try
{
    if (argc < 6)
        throw std::invalid_argument("usage: bench PARTY WARMUPS TRIALS TARGET_MS WIDTH...");
    int party = integer(argv[1]), warmups = integer(argv[2]), trials = integer(argv[3]);
    int target_ms = integer(argv[4]);
    if (warmups < 0 || trials < 1 || target_ms < 1)
        throw std::invalid_argument("invalid measurement settings");
    KonaBenchAffinity::bind_fixed_cpu(party);
    std::cout << std::setprecision(17) << "PRIMITIVE_CONFIG native_prng_use_aes="
#ifdef USE_AES
              << 1
#else
              << 0
#endif
              << '\n';
    for (int index = 5; index < argc; ++index)
    {
        int width = integer(argv[index]);
        if (width < 1 || width > 1000000)
            throw std::invalid_argument("invalid batch width");
        Inputs in(width);
        for (const auto& info : operations)
            for (bool chain : {false, true})
            {
#define RUN(name) case Op::name: run<Op::name>(info, in, chain, warmups, trials, target_ms * 1e6); break
                switch (info.code)
                {
                    RUN(xor1); RUN(xor64); RUN(and1); RUN(and64);
                    RUN(add); RUN(sub); RUN(mul); RUN(ext);
                    RUN(g); RUN(conv); RUN(encode);
                }
#undef RUN
            }
    }
}
catch (const std::exception& error)
{
    std::cerr << error.what() << '\n';
    return 1;
}
