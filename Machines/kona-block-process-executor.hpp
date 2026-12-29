#ifndef KONA_BLOCK_PROCESS_EXECUTOR_HPP
#define KONA_BLOCK_PROCESS_EXECUTOR_HPP

#include <cerrno>
#include <cstdint>
#include <poll.h>
#include <sys/prctl.h>
#include <unistd.h>
#include "Machines/kona-bench-affinity.hpp"
#include "Machines/kona-cut-v3.hpp"

namespace KonaBlockProcess
{
using namespace KonaCutV3;
using Ring = Z2<64>;
using Pair = SharePair<64>;

inline void bind_worker(int party, int block, int cpu)
{
    if (!block)
    {
        if (cpu != KonaBenchAffinity::cpu_for_party(party))
            throw std::invalid_argument("block 0 must use the fixed party CPU");
        KonaBenchAffinity::bind_fixed_cpu(party);
        return;
    }
    cpu_set_t allowed, target;
    if (cpu < 0 || cpu >= CPU_SETSIZE ||
            sched_getaffinity(0, sizeof(allowed), &allowed) || !CPU_ISSET(cpu, &allowed))
        throw std::invalid_argument("worker CPU outside inherited affinity");
    CPU_ZERO(&target);
    CPU_SET(cpu, &target);
    if (sched_setaffinity(0, sizeof(target), &target) ||
            sched_getaffinity(0, sizeof(allowed), &allowed) ||
            CPU_COUNT(&allowed) != 1 || !CPU_ISSET(cpu, &allowed) || sched_getcpu() != cpu)
        throw std::runtime_error("worker affinity verification failed");
}

inline int64_t now_ns()
{
    timespec ts{};
    if (clock_gettime(CLOCK_MONOTONIC, &ts))
        throw std::runtime_error("CLOCK_MONOTONIC unavailable");
    return int64_t(ts.tv_sec) * 1000000000 + ts.tv_nsec;
}

inline void wait_until(int64_t ns)
{
    timespec ts{time_t(ns / 1000000000), long(ns % 1000000000)};
    int result;
    do
        result = clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &ts, nullptr);
    while (result == EINTR);
    if (result)
        throw std::runtime_error("absolute start wait failed");
}

inline void pipe_read(int fd, void* buffer, size_t count)
{
    auto* ptr = static_cast<char*>(buffer);
    while (count)
    {
        auto result = ::read(fd, ptr, count);
        if (result < 0 && errno == EINTR)
            continue;
        if (result <= 0)
            throw std::runtime_error("candidate or control pipe closed during read");
        ptr += result;
        count -= result;
    }
}

inline void pipe_write(int fd, const void* buffer, size_t count)
{
    auto* ptr = static_cast<const char*>(buffer);
    while (count)
    {
        auto result = ::write(fd, ptr, count);
        if (result < 0 && errno == EINTR)
            continue;
        if (result <= 0)
            throw std::runtime_error("candidate or control pipe closed during write");
        ptr += result;
        count -= result;
    }
}

// One event per worker per barrier, with exactly one timestamp response.
// Anonymous candidate pipes are passed only to their same-party endpoints.
struct Control
{
    int ready, gate;
    uint8_t id;

    int64_t barrier() const
    {
        pipe_write(ready, &id, sizeof(id));
        int64_t stamp;
        pipe_read(gate, &stamp, sizeof(stamp));
        return stamp;
    }
};

inline void send_candidates(int fd, const vector<Pair>& candidates)
{
    octetStream data;
    for (const auto& candidate : candidates)
        for (const auto& share : candidate)
            share.pack(data);
    pipe_write(fd, data.get_data(), data.get_length());
}

inline vector<Pair> receive_candidates(int fd, size_t count, int64_t& wait_ns)
{
    octetStream data;
    constexpr size_t pair_bytes = 2 * sizeof(uint64_t);
    pollfd pending{fd, POLLIN, 0};
    const auto wait = now_ns();
    int ready;
    do
        ready = poll(&pending, 1, -1);
    while (ready < 0 && errno == EINTR);
    wait_ns += now_ns() - wait;
    if (ready <= 0 || !(pending.revents & POLLIN))
        throw std::runtime_error("candidate pipe closed before transfer");
    pipe_read(fd, data.append(count * pair_bytes), count * pair_bytes);
    vector<Pair> result(count);
    for (auto& candidate : result)
        for (auto& share : candidate)
            share.unpack(data);
    if (!data.done())
        throw std::runtime_error("candidate framing mismatch");
    return result;
}

struct Metrics
{
    uint64_t bytes = 0, actions = 0, rounds = 0, evaluations = 0, comparisons = 0;
    double communication_ms = 0, dcf_eval_ms = 0, dcf_correction_ms = 0;

    template<class Operation>
    void batch(size_t width, Backend backend, RealTwoPartyPlayer& player,
            KonaDcfCompare::Compare64<64>& dcf, Operation operation)
    {
        const auto comm = player.total_comm();
        const auto prior = dcf.get_stats();
        operation();
        auto delta = player.total_comm() - comm;
        const auto& stats = dcf.get_stats();
        const auto expected = batch_shape(width, backend);
        uint64_t sent_actions = 0;
        for (auto& entry : delta)
        {
            sent_actions += entry.second.rounds;
            communication_ms += 1000 * entry.second.timer.elapsed();
        }
        const uint64_t calls = stats.evaluate_calls - prior.evaluate_calls;
        if (delta.sent != expected.bytes || sent_actions != 2 * expected.exchanges ||
                calls != expected.dcf_calls)
            throw std::runtime_error("batch communication or evaluation accounting failed");
        bytes += delta.sent;
        actions += sent_actions;
        rounds += expected.logical;
        evaluations += calls;
        comparisons += backend == Backend::AUTO ? 0 : width;
        dcf_eval_ms += 1000 * (stats.evaluate_time - prior.evaluate_time).count();
        dcf_correction_ms += 1000 * (stats.correction_time - prior.correction_time).count();
    }
};

inline uint64_t digest(uint64_t prior, uint64_t value)
{
    return (prior ^ value) * 1099511628211ULL;
}
inline constexpr uint64_t digest_seed = 1469598103934665603ULL;

inline uint64_t share_digest(const vector<Pair>& pairs, uint64_t initial = digest_seed)
{
    for (const auto& pair : pairs)
        for (const auto& share : pair)
            initial = digest(initial, share.get_limb(0));
    return initial;
}
}
#endif
