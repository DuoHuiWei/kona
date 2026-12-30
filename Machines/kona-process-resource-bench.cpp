#define main unused_legacy_primitive_entry
#include "kona-primitive-cost-bench.cpp"
#undef main

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <csignal>
#include <sys/prctl.h>
#include <unistd.h>

#include "Networking/Player.h"
#include "Networking/Server.h"

namespace {
// Keep the previous standalone study's disjoint-buffer sweep and timed gate.
using Stamp = int64_t;

Stamp stamp()
{
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
            Clock::now().time_since_epoch()).count();
}

struct Gate
{
    int receive, send;
    Stamp transfer(Stamp value) const
    {
        auto write = [&](int fd, char* pointer, size_t length) { return ::write(fd, pointer, length); };
        auto read = [&](int fd, char* pointer, size_t length) { return ::read(fd, pointer, length); };
        auto fully = [&](auto operation, int fd) {
            auto* bytes = reinterpret_cast<char*>(&value);
            size_t offset = 0;
            while (offset < sizeof(value))
            {
                auto used = operation(fd, bytes + offset, sizeof(value) - offset);
                if (used < 0 && errno == EINTR)
                    continue;
                if (used <= 0)
                    throw std::runtime_error("local controller pipe closed");
                offset += used;
            }
        };
        fully(write, send);
        fully(read, receive);
        return value;
    }

    Stamp begin() const
    {
        const auto release = transfer(-1);
        if (release <= 0)
            throw std::runtime_error("invalid local release timestamp");
        timespec time{time_t(release / 1000000000), long(release % 1000000000)};
        int error;
        do
            error = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &time, nullptr);
        while (error == EINTR);
        if (error)
            throw std::runtime_error("local timed release failed");
        return release;
    }
};

// A worker owns a contiguous slice; its output never aliases the read-only
// input ranges. Present that contract directly to GCC. The original inlined
// loop autovectorizes, but a closure loading vector metadata through erased
// captures left the byte-wise kernels scalar.
template<Op op, class T>
[[gnu::noinline]] void binary_sweeps(T* __restrict out, const T* __restrict a,
        const T* __restrict b, size_t count, uint64_t repeats)
{
    for (uint64_t rep = 0; rep < repeats; ++rep)
    {
        for (size_t i = 0; i < count; ++i)
            out[i] = binary<op>(a[i], b[i]);
        asm volatile("" : : "r"(out) : "memory");
    }
}

[[gnu::noinline]] void ext_sweeps(uint8_t* __restrict out, const Ring* __restrict a,
        const unsigned* __restrict index, size_t count, uint64_t repeats)
{
    for (uint64_t rep = 0; rep < repeats; ++rep)
    {
        for (size_t i = 0; i < count; ++i)
            out[i] = uint8_t(a[i].get_bit(index[i]));
        asm volatile("" : : "r"(out) : "memory");
    }
}

[[gnu::noinline]] void encode_sweeps(Seed* __restrict out, const uint64_t* __restrict a,
        size_t count, uint64_t repeats)
{
    for (uint64_t rep = 0; rep < repeats; ++rep)
    {
        for (size_t i = 0; i < count; ++i)
            out[i] = encode_seed(a[i]);
        asm volatile("" : : "r"(out) : "memory");
    }
}

template<Op op, class T>
[[gnu::noinline]] void prng_sweeps(T* __restrict out, const Seed* seeds, PRNG& prng,
        size_t count, uint64_t repeats)
{
    for (uint64_t rep = 0; rep < repeats; ++rep)
    {
        for (size_t i = 0; i < count; ++i)
            out[i] = kernel<op>(prng, seeds[i]);
        asm volatile("" : : "r"(out) : "memory");
    }
}

void bind(int party, int slot)
{
    const int cpu = KonaBenchAffinity::cpu_for_party(party) + 4 * slot;
    cpu_set_t mask;
    if (sched_getaffinity(0, sizeof(mask), &mask) || !CPU_ISSET(cpu, &mask))
        throw std::runtime_error("assigned CPU excluded by inherited affinity");
    CPU_ZERO(&mask);
    CPU_SET(cpu, &mask);
    if (sched_setaffinity(0, sizeof(mask), &mask) ||
            sched_getaffinity(0, sizeof(mask), &mask) || CPU_COUNT(&mask) != 1 ||
            !CPU_ISSET(cpu, &mask) || sched_getcpu() != cpu)
        throw std::runtime_error("process affinity verification failed");
    std::cout << "AFFINITY " << getpid() << ',' << party << ',' << slot << ',' << cpu << std::endl;
}

struct Compute
{
    const Gate& gate;
    int slot, processes, warmups, trials;
    Stamp floor;

    template<class T, class Sweep, class Dependent, class Initial>
    void measure(const Operation& op, size_t width, bool chain, Sweep sweep,
            Dependent dependent, Initial initial) const
    {
        const size_t count = width / processes;
        const size_t begin = count * slot;
        const T seed = initial(begin);
        std::vector<T> output(count);
        const char* mode = chain ? "slice-chain" : "batch";
        std::cout << "CONDITION " << op.name << ',' << mode << ',' << width << std::endl;

        auto sample = [&](uint64_t repeats, int trial, unsigned attempt) {
            T state = seed;
            const auto release = gate.begin();
            const auto start = stamp();
            if (chain)
            {
                for (uint64_t rep = 0; rep < repeats; ++rep)
                    for (size_t i = begin; i < begin + count; ++i)
                        state = dependent(state, i);
                asm volatile("" : : "m"(state) : "memory");
            }
            else
                sweep(output.data(), begin, count, repeats);
            const auto stop = stamp();
            const auto shortest = gate.transfer(stop - start);
            uint64_t checksum = 0;
            if (chain)
                checksum = digest(state);
            else
                for (const auto& value : output)
                    checksum = 131 * checksum + digest(value);
            std::cout << "COMPUTE " << op.name << ',' << mode << ',' << width << ',' << op.bits
                      << ',' << trial << ',' << attempt << ',' << repeats << ',' << begin << ',' << count
                      << ',' << release << ',' << start << ',' << stop << ',' << shortest << ','
                      << checksum << '\n';
            return shortest;
        };
        uint64_t repeats = 1;
        auto grow = [&](Stamp elapsed) {
            const double factor = std::clamp(1.08 * floor / std::max<Stamp>(1, elapsed), 1.03, 32.0);
            if (repeats >= (std::numeric_limits<uint64_t>::max() / width) / factor)
                throw std::runtime_error("repeat count overflow");
            repeats = std::max(repeats + 1, uint64_t(std::ceil(repeats * factor)));
        };
        unsigned attempt = 0;
        for (auto elapsed = sample(repeats, 0, ++attempt); elapsed < floor;
                elapsed = sample(repeats, 0, ++attempt))
            grow(elapsed);
        for (int i = 1; i <= warmups; ++i)
            sample(repeats, -i, 1);
        for (int trial = 1; trial <= trials; ++trial)
        {
            attempt = 0;
            for (auto elapsed = sample(repeats, trial, ++attempt); elapsed < floor;
                    elapsed = sample(repeats, trial, ++attempt))
                grow(elapsed);
        }
    }
};

template<Op op>
void run_compute(const Operation& info, const Inputs& in, bool chain, const Compute& run)
{
    auto bench = [&](auto sweep, auto dependent, auto initial) {
        run.measure<decltype(initial(0))>(info, in.a.size(), chain, sweep, dependent, initial);
    };
    auto with_binary = [&](const auto& a, const auto& b) {
        bench([lhs=a.data(), rhs=b.data()](auto* dst, size_t begin, size_t n, uint64_t repeats) {
                binary_sweeps<op>(dst, lhs+begin, rhs+begin, n, repeats);
            }, [&](auto state, size_t i) {
                auto result = binary<op>(state, b[i]);
                asm volatile("" : "+g"(result));
                return result;
            }, [&](size_t i) { return a[i]; });
    };
    if constexpr (op == Op::xor1 || op == Op::and1)
        with_binary(in.bit_a, in.bit_b);
    else if constexpr (op == Op::xor64 || op == Op::and64)
        with_binary(in.a, in.b);
    else if constexpr (op == Op::add || op == Op::sub || op == Op::mul)
        with_binary(in.ring_a, in.ring_b);
    else if constexpr (op == Op::ext)
        bench([&](uint8_t* dst, size_t begin, size_t n, uint64_t repeats) {
                ext_sweeps(dst, in.ring_a.data()+begin, in.index.data()+begin, n, repeats);
            }, [&](uint8_t state, size_t i) { return uint8_t(in.ring_a[i].get_bit(in.index[i] ^ state)); },
            [](size_t) { return uint8_t(0); });
    else if constexpr (op == Op::encode)
        bench([&](Seed* dst, size_t begin, size_t n, uint64_t repeats) {
                encode_sweeps(dst, in.a.data()+begin, n, repeats);
            }, [&](const Seed& state, size_t i) {
                auto result = encode_seed(in.a[i] ^ state.back());
                asm volatile("" : : "m"(result));
                return result;
            }, [&](size_t i) { return in.seeds[i]; });
    else
    {
        PRNG prng;
        using Result = decltype(kernel<op>(prng, in.seeds[0]));
        bench([&](Result* dst, size_t begin, size_t n, uint64_t repeats) {
                prng_sweeps<op>(dst, in.seeds.data()+begin, prng, n, repeats);
            }, [&](const Result& state, size_t i) {
                Seed seed = in.seeds[i];
                if constexpr (op == Op::g)
                    seed.back() ^= octet(state.s1);
                else
                    seed.back() ^= octet(state);
                auto result = kernel<op>(prng, seed);
                if constexpr (op == Op::g)
                    asm volatile("" : : "r"(result.t0), "r"(result.v0), "r"(result.s0),
                            "r"(result.t1), "r"(result.v1), "r"(result.s1));
                return result;
            }, [](size_t) { return Result{}; });
    }
}

octet public_byte(int sender, int slot, size_t round, size_t i)
{
    return octet(59 * sender + 13 * slot + 31 * round + (i ^ (i >> 8)));
}

void communicate(const Gate& gate, int party, int slot, int port, size_t width, std::string mode)
{
    if (!width || (mode != "ppc" && mode != "dcf"))
        throw std::invalid_argument("invalid transport shape");
    const std::vector<size_t> shape = mode == "ppc" ?
            std::vector<size_t>{16,16,8,4,4,4,2,16} : std::vector<size_t>{8};
    const auto setup_start = stamp();
    Names names;
    Server::start_networking(names, party, 2, "127.0.0.1", port, Names::DEFAULT_PORT);
    RealTwoPartyPlayer player(names, 1-party, 0);
    const auto connected = stamp();
    struct Round
    {
        octetStream out, in;
        Stamp start = 0, stop = 0;
    };
    auto prepare = [&](Round& round, size_t size, size_t index) {
        auto* data = round.out.append(size);
        for (size_t i = 0; i < size; ++i)
            data[i] = public_byte(party, slot, index, i);
        round.in.resize_min(size);
    };
    auto verify = [&](const Round& round, size_t index) {
        const size_t bytes = round.in.get_length();
        if (bytes != round.out.get_length())
            throw std::runtime_error("received length mismatch");
        for (size_t i = 0; i < bytes; ++i)
            if (round.in.get_data()[i] != public_byte(1-party, slot, index, i))
                throw std::runtime_error("public payload mismatch");
    };
    std::array<Round, 2> warmup;
    for (size_t i = 0; i < warmup.size(); ++i)
        prepare(warmup[i], 1 << 20, 16+i);
    std::vector<Round> rounds(shape.size());
    for (size_t i = 0; i < shape.size(); ++i)
        prepare(rounds[i], shape[i]*width, i);
    auto exchange = [&](Round& round) {
        round.start = stamp();
        player.exchange_concurrent(round.out, round.in);
        round.stop = stamp();
    };

    const auto warm_release = gate.begin();
    for (auto& round : warmup)
        exchange(round);
    const auto before = player.total_comm();
    const auto release = gate.begin();
    const auto start = stamp();
    for (auto& round : rounds)
        exchange(round);
    const auto stop = stamp();
    const auto delta = player.total_comm() - before;
    const auto& stats = delta.at("Exchanging full-duplex");
    size_t expected = 0;
    for (size_t i = 0; i < rounds.size(); ++i)
    {
        verify(rounds[i], i);
        expected += shape[i]*width;
    }
    for (size_t i = 0; i < warmup.size(); ++i)
        verify(warmup[i], 16+i);
    if (delta.sent != expected || stats.data != 2*expected || stats.rounds != 2*shape.size())
        throw std::runtime_error("Exchanger accounting mismatch");

    std::cout << "COMM " << mode << ',' << width << ',' << setup_start << ',' << connected
              << ',' << warm_release << ',' << warmup.front().start << ',' << warmup.back().stop
              << ',' << release << ',' << start << ',' << stop << ',' << delta.sent
              << ',' << stats.data-delta.sent << ',' << stats.rounds/2 << ",PASS\n";
    auto print = [](const auto& sequence, const char* stage) {
        for (size_t i = 0; i < sequence.size(); ++i)
        {
            const auto& round = sequence[i];
            std::cout << "ROUND " << stage << ',' << i+1 << ',' << round.start << ',' << round.stop
                      << ',' << round.out.get_length() << ',' << round.in.get_length() << '\n';
        }
    };
    print(warmup, "warmup");
    print(rounds, "formal");
}
}

int main(int argc, char** argv)
try
{
    if (argc < 10 || prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != integer(argv[1]))
        throw std::runtime_error("missing controller or invalid arguments");
    std::signal(SIGPIPE, SIG_IGN);
    const Gate gate{integer(argv[2]), integer(argv[3])};
    const int party = integer(argv[4]), slot = integer(argv[5]), processes = integer(argv[6]);
    if ((processes != 1 && processes != 2 && processes != 4) || slot < 0 || slot >= processes)
        throw std::invalid_argument("invalid process allocation");
    bind(party, slot);
    if (std::string(argv[7]) == "comm")
    {
        if (argc != 11)
            throw std::invalid_argument("invalid communication settings");
        communicate(gate, party, slot, integer(argv[8]), integer(argv[9]), argv[10]);
        return 0;
    }
    if (std::string(argv[7]) != "compute" || argc < 12)
        throw std::invalid_argument("invalid compute settings");
    const Compute run{gate, slot, processes, integer(argv[8]), integer(argv[9]),
            int64_t(integer(argv[10]))*1000000};
    if (run.warmups < 0 || run.trials <= 0 || run.floor <= 0)
        throw std::invalid_argument("invalid sampling settings");
    for (int i = 11; i < argc; ++i)
    {
        const int width = integer(argv[i]);
        if (width < processes || width % processes || width > 1000000)
            throw std::invalid_argument("width not evenly divisible by process count");
        const Inputs in(width);
        for (const auto& op : operations)
            for (bool chain : {false, true})
            {
#define PROCESS_RUN(name) case Op::name: run_compute<Op::name>(op, in, chain, run); break
                switch (op.code)
                {
                    PROCESS_RUN(xor1); PROCESS_RUN(xor64); PROCESS_RUN(and1); PROCESS_RUN(and64);
                    PROCESS_RUN(add); PROCESS_RUN(sub); PROCESS_RUN(mul); PROCESS_RUN(ext);
                    PROCESS_RUN(g); PROCESS_RUN(conv); PROCESS_RUN(encode);
                }
#undef PROCESS_RUN
            }
    }
}
catch (const std::exception& error)
{
    std::cerr << error.what() << '\n';
    return 1;
}
