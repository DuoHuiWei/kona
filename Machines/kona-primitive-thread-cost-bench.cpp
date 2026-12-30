// The frozen stand-alone benchmark remains byte-identical. Reuse its internal
// operation table, deterministic inputs, kernels and digest in this executable.
#define main unused_legacy_primitive_entry
#include "kona-primitive-cost-bench.cpp"
#undef main

#include "kona-local-executor.hpp"
#include <cerrno>
#include <cmath>
#include <csignal>
#include <set>
#include <sys/prctl.h>
#include <unistd.h>

namespace {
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

struct alignas(64) WorkerPrng { PRNG state; };

struct alignas(64) Interval
{
    Stamp begin = 0, end = 0;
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

template<class T, class Sweep, class Dependent>
void measure_threaded(const Operation& info, bool chain, size_t width, int warmups, int trials,
        Stamp target, KonaLocal::Executor& executor, const Gate& gate, T initial,
        Sweep sweep, Dependent dependent)
{
    std::vector<T> out(width);
    std::vector<Interval> intervals(executor.size());
    const size_t active = chain ? 1 : std::min(executor.size(), width);
    auto sample = [&](uint64_t repeats, int trial) {
        executor.reset_stats();
        T state = initial;
        const auto release = gate.begin();
        const auto start = stamp();
        if (chain)
        {
            for (uint64_t rep = 0; rep < repeats; ++rep)
                for (size_t i = 0; i < width; ++i)
                    state = dependent(state, i);
            asm volatile("" : : "m"(state) : "memory");
        }
        else
            executor.parallel_for(width, [&](size_t worker, size_t begin, size_t end) {
                intervals[worker].begin = stamp();
                sweep(worker, begin, end - begin, out.data() + begin, repeats);
                intervals[worker].end = stamp();
            });
        const auto stop = stamp();
        const auto elapsed = stop-start;
        const auto common_elapsed = gate.transfer(elapsed);
        if (trial && common_elapsed >= target)
        {
            uint64_t checksum = 0;
            Stamp low = start, high = stop;
            if (chain)
                checksum = digest(state);
            else
            {
                low = stop;
                high = start;
                size_t items = 0;
                for (size_t worker = 0; worker < active; ++worker)
                {
                    low = std::min(low, intervals[worker].begin);
                    high = std::max(high, intervals[worker].end);
                    const auto& stats = executor.worker_stats()[worker];
                    if (stats.tasks != 1 || intervals[worker].begin >= intervals[worker].end)
                        throw std::runtime_error("incomplete worker slice");
                    items += stats.items;
                }
                if (items != width)
                    throw std::runtime_error("workers did not cover exactly one total batch");
                for (const auto& value : out)
                    checksum = 131 * checksum + digest(value);
            }
            const char* mode = chain ? "chain" : "batch";
            const auto count = repeats * width;
            const auto cost = double(elapsed) / count;
            const auto& stages = executor.stage_timing();
            std::cout << "PRIMITIVE " << info.name << ',' << mode << ',' << width << ',' << info.bits
                      << ',' << trial << ',' << repeats << ',' << elapsed << ',' << cost << ','
                      << cost / info.bits << ',' << checksum << '\n';
            std::cout << "WINDOW " << info.name << ',' << mode << ',' << width << ',' << trial
                      << ',' << release << ',' << start << ',' << stop << ',' << low << ',' << high
                      << ',' << stages.dispatch_ms * 1e6 << ',' << stages.wait_ms * 1e6
                      << ',' << count << ',' << active << '\n';
            for (size_t worker = 0; worker < active; ++worker)
            {
                const auto& stats = executor.worker_stats()[worker];
                std::cout << "SLICE " << info.name << ',' << mode << ',' << width << ',' << trial
                          << ',' << worker << ',' << stats.cpu << ',' << repeats * (chain ? width : stats.items)
                          << ',' << (chain ? start : intervals[worker].begin)
                          << ',' << (chain ? stop : intervals[worker].end) << '\n';
            }
            std::cout.flush();
        }
        return common_elapsed;
    };

    uint64_t repeats = 1;
    const uint64_t limit = std::numeric_limits<uint64_t>::max() / width;
    auto grow = [&](Stamp elapsed) {
        // Project from both parties' shorter window. Keep recalibrating if
        // a later sample misses the same 100 ms floor used by the legacy bench.
        const double factor = std::clamp(1.08 * target / std::max<Stamp>(1, elapsed), 1.03, 32.0);
        if (repeats >= limit / factor)
            throw std::runtime_error("repeat count overflow");
        repeats = std::max(repeats + 1, uint64_t(std::ceil(repeats * factor)));
    };
    for (auto elapsed = sample(repeats, 0); elapsed < target; elapsed = sample(repeats, 0))
        grow(elapsed);
    for (int warmup = 0; warmup < warmups; ++warmup)
        sample(repeats, 0);
    for (int trial = 1; trial <= trials; ++trial)
        for (auto elapsed = sample(repeats, trial); elapsed < target; elapsed = sample(repeats, trial))
            grow(elapsed);
}

template<Op op>
void run_threaded(const Operation& info, const Inputs& in, bool chain, int warmups, int trials,
        Stamp target, KonaLocal::Executor& executor, const Gate& gate)
{
    auto bench = [&](auto initial, auto sweep, auto dependent) {
        measure_threaded(info, chain, in.a.size(), warmups, trials, target,
                executor, gate, initial, sweep, dependent);
    };
    auto bench_binary = [&](const auto& a, const auto& b) {
        bench(a[0], [lhs=a.data(), rhs=b.data()](size_t, size_t begin, size_t count,
                auto* out, uint64_t repeats) { binary_sweeps<op>(out, lhs+begin, rhs+begin, count, repeats); },
                [&](auto state, size_t i) {
                    auto result = binary<op>(state, b[i]);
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
        bench(uint8_t(0), [a=in.ring_a.data(), index=in.index.data()](size_t, size_t begin,
                size_t count, uint8_t* out, uint64_t repeats) { ext_sweeps(out,a+begin,index+begin,count,repeats); },
                [&](uint8_t state, size_t i) { return uint8_t(in.ring_a[i].get_bit(in.index[i] ^ state)); });
    else if constexpr (op == Op::encode)
        bench(in.seeds[0], [a=in.a.data()](size_t, size_t begin, size_t count,
                Seed* out, uint64_t repeats) { encode_sweeps(out,a+begin,count,repeats); },
                [&](const Seed& state, size_t i) {
                    auto result = encode_seed(in.a[i] ^ state.back());
                    asm volatile("" : : "m"(result));
                    return result;
                });
    else
    {
        // State belongs to its worker and is unused by the other slices.
        std::vector<WorkerPrng> prng(executor.size());
        using Result = decltype(kernel<op>(prng[0].state, in.seeds[0]));
        bench(Result{}, [&prng, seeds=in.seeds.data()](size_t worker, size_t begin, size_t count,
                Result* out, uint64_t repeats) { prng_sweeps<op>(out,seeds+begin,prng[worker].state,count,repeats); },
                [&](const Result& state, size_t i) {
                    Seed seed = in.seeds[i];
                    if constexpr (op == Op::g)
                        seed.back() ^= octet(state.s1);
                    else
                        seed.back() ^= octet(state);
                    auto result = kernel<op>(prng[0].state, seed);
                    if constexpr (op == Op::g)
                        asm volatile("" : : "r"(result.t0), "r"(result.v0), "r"(result.s0),
                                "r"(result.t1), "r"(result.v1), "r"(result.s1));
                    return result;
                });
    }
}
}

int main(int argc, char** argv)
try
{
    if (argc < 10)
        throw std::invalid_argument("internal worker requires controller and experiment settings");
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) || getppid() != integer(argv[1]))
        throw std::runtime_error("missing measurement controller");
    std::signal(SIGPIPE, SIG_IGN);
    const Gate gate{integer(argv[2]), integer(argv[3])};
    const int party = integer(argv[4]), cores = integer(argv[5]), warmups = integer(argv[6]);
    const int trials = integer(argv[7]), target = integer(argv[8]);
    if ((cores != 1 && cores != 2 && cores != 4) || warmups < 0 || trials <= 0 || target <= 0)
        throw std::invalid_argument("invalid thread benchmark settings");
    cpu_set_t available;
    if (sched_getaffinity(0, sizeof(available), &available))
        throw std::runtime_error("cannot read inherited affinity");
    std::vector<int> cpus;
    std::set<std::pair<std::string,std::string>> topology;
    for (int p = 0; p < 2; ++p)
        for (int i = 0; i < cores; ++i)
        {
            const int cpu = KonaBenchAffinity::cpu_for_party(p) + 4*i;
            const auto package = KonaBenchAffinity::topology(cpu,"physical_package_id");
            const auto core = KonaBenchAffinity::topology(cpu,"core_id");
            if (!CPU_ISSET(cpu,&available) || package=="UNKNOWN" || core=="UNKNOWN" ||
                    !topology.emplace(package,core).second)
                throw std::runtime_error("invalid guest CPU budget");
            if (p == party)
                cpus.push_back(cpu);
        }
    if (cpus.empty())
        throw std::invalid_argument("invalid party");
    // Match ThreadParallel: validate the inherited set before fixing the
    // coordinator, then let the executor pin each worker to its assigned CPU.
    KonaBenchAffinity::bind_fixed_cpu(party);
    KonaLocal::Executor executor(cpus, [] {}, true);
    std::cout << std::setprecision(17) << "PRIMITIVE_CONFIG native_prng_use_aes="
#ifdef USE_AES
              << 1
#else
              << 0
#endif
              << '\n';
    for (int i=9; i<argc; ++i)
    {
        const int width = integer(argv[i]);
        if (width <= 0 || width > 1000000)
            throw std::invalid_argument("invalid batch width");
        Inputs in(width);
        for (const auto& info : operations)
            for (bool chain : {false,true})
            {
                std::cout << "CONDITION operation=" << info.name << " mode=" << (chain ? "chain" : "batch")
                          << " width=" << width << std::endl;
#define THREAD_RUN(name) case Op::name: run_threaded<Op::name>(info,in,chain,warmups,                     trials,int64_t(target)*1000000,executor,gate); break
                switch (info.code)
                {
                    THREAD_RUN(xor1); THREAD_RUN(xor64); THREAD_RUN(and1); THREAD_RUN(and64);
                    THREAD_RUN(add); THREAD_RUN(sub); THREAD_RUN(mul); THREAD_RUN(ext);
                    THREAD_RUN(g); THREAD_RUN(conv); THREAD_RUN(encode);
                }
#undef THREAD_RUN
            }
    }
}
catch (const std::exception& error)
{
    std::cerr << error.what() << '\n';
    return 1;
}
