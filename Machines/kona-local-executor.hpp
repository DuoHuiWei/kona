#ifndef KONA_LOCAL_EXECUTOR_HPP
#define KONA_LOCAL_EXECUTOR_HPP

#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <exception>
#include <functional>
#include <mutex>
#include <pthread.h>
#include <sched.h>
#include <stdexcept>
#include <thread>
#include <time.h>
#include <vector>

namespace KonaLocal
{
// The caller owns worker 0 and invokes each stage synchronously. Workers may
// write disjoint ranges and must leave networking and material cursors to it.
class Executor
{
public:
    struct WorkerStats
    {
        int cpu = -1;
        size_t tasks = 0, items = 0;
        double cpu_ms = 0;
    };

    struct Timing
    {
        size_t stages = 0;
        double wall_ms = 0, dispatch_ms = 0, wait_ms = 0;
    };

    using Task = std::function<void(size_t, size_t, size_t)>;
    using Initialize = std::function<void()>;

private:
    using Clock = std::chrono::steady_clock;
    std::vector<WorkerStats> workers;
    std::vector<std::thread> threads;
    std::vector<clockid_t> cpu_clocks;
    std::vector<std::exception_ptr> errors;
    std::mutex mutex;
    std::condition_variable changed, finished;
    Task task;
    Timing timing;
    size_t generation = 0, ready = 0, pending = 0, count = 0;
    bool stopping = false;

    static long long cpu_ns(clockid_t clock = CLOCK_THREAD_CPUTIME_ID)
    {
        timespec ts{};
        if (clock_gettime(clock, &ts))
            throw std::runtime_error("cannot read worker CPU time");
        return ts.tv_sec * 1000000000LL + ts.tv_nsec;
    }

    static double ms(Clock::duration interval)
    {
        return std::chrono::duration<double, std::milli>(interval).count();
    }

    static void check_affinity(int cpu)
    {
        cpu_set_t current;
        if (sched_getaffinity(0, sizeof(current), &current) || CPU_COUNT(&current) != 1 ||
                !CPU_ISSET(cpu, &current) || sched_getcpu() != cpu)
            throw std::runtime_error("local executor worker affinity mismatch");
    }

    void run_range(size_t worker)
    {
        const size_t parts = workers.size();
        const size_t begin = (count / parts) * worker + std::min(worker, count % parts);
        const size_t end = (count / parts) * (worker + 1) + std::min(worker + 1, count % parts);
        if (begin == end)
            return;
        try
        {
            const auto start = cpu_clocks.empty() ? cpu_ns() : 0;
            task(worker, begin, end);
            auto& stats = workers[worker];
            if (cpu_clocks.empty())
                stats.cpu_ms += (cpu_ns() - start) / 1e6;
            ++stats.tasks;
            stats.items += end - begin;
        }
        catch (...)
        {
            errors[worker] = std::current_exception();
        }
    }

    void worker_loop(size_t worker, int cpu, const Initialize& initialize)
    {
        try
        {
            cpu_set_t target;
            CPU_ZERO(&target);
            CPU_SET(cpu, &target);
            if (sched_setaffinity(0, sizeof(target), &target))
                throw std::runtime_error("cannot bind local executor worker");
            check_affinity(cpu);
            workers[worker].cpu = sched_getcpu();
            initialize();
        }
        catch (...)
        {
            errors[worker] = std::current_exception();
        }

        std::unique_lock<std::mutex> lock(mutex);
        ++ready;
        finished.notify_one();
        size_t observed = 0;
        while (true)
        {
            changed.wait(lock, [&] { return stopping || observed != generation; });
            if (stopping)
                return;
            observed = generation;
            lock.unlock();
            run_range(worker);
            lock.lock();
            if (--pending == 0)
                finished.notify_one();
        }
    }

    void stop()
    {
        {
            std::lock_guard<std::mutex> lock(mutex);
            stopping = true;
        }
        changed.notify_all();
        for (auto& thread : threads)
            thread.join();
    }

    void rethrow_errors() const
    {
        for (const auto& error : errors)
            if (error)
                std::rethrow_exception(error);
    }

public:
    explicit Executor(const std::vector<int>& cpus, Initialize initialize = [] {},
            bool whole_window_cpu = false)
        : workers(cpus.size()), cpu_clocks(whole_window_cpu ? cpus.size() : 0), errors(cpus.size())
    {
        if (cpus.empty() || std::any_of(cpus.begin(), cpus.end(),
                    [](int cpu) { return cpu < 0 || cpu >= CPU_SETSIZE; }))
            throw std::invalid_argument("invalid local executor CPU set");
        check_affinity(cpus[0]);
        workers[0].cpu = sched_getcpu();
        initialize();
        try
        {
            for (size_t i = 1; i < cpus.size(); ++i)
                threads.emplace_back([this, i, cpu = cpus[i], initialize] {
                    worker_loop(i, cpu, initialize);
                });
            std::unique_lock<std::mutex> lock(mutex);
            finished.wait(lock, [&] { return ready == threads.size(); });
            rethrow_errors();
            if (!cpu_clocks.empty())
                for (size_t i = 0; i < cpu_clocks.size(); ++i)
                    if (pthread_getcpuclockid(i ? threads[i - 1].native_handle() : pthread_self(),
                                &cpu_clocks[i]))
                        throw std::runtime_error("cannot obtain local executor CPU clock");
        }
        catch (...)
        {
            stop();
            throw;
        }
    }

    Executor(const Executor&) = delete;
    Executor& operator=(const Executor&) = delete;
    ~Executor() { stop(); }

    void parallel_for(size_t items, Task operation)
    {
        if (!items)
            return;
        const auto start = Clock::now();
        {
            std::lock_guard<std::mutex> lock(mutex);
            std::fill(errors.begin(), errors.end(), nullptr);
            task = std::move(operation);
            count = items;
            pending = threads.size();
            ++generation;
        }
        if (!threads.empty())
            changed.notify_all();
        const auto dispatched = Clock::now();
        run_range(0);
        const auto wait = Clock::now();
        if (!threads.empty())
        {
            std::unique_lock<std::mutex> lock(mutex);
            finished.wait(lock, [&] { return pending == 0; });
        }
        const auto end = Clock::now();
        ++timing.stages;
        timing.wall_ms += ms(end - start);
        timing.dispatch_ms += ms(dispatched - start);
        timing.wait_ms += ms(end - wait);
        task = {};
        rethrow_errors();
    }

    // Called by the coordinator only, with no stage in flight.
    void reset_stats()
    {
        timing = {};
        for (auto& worker : workers)
            worker = WorkerStats{worker.cpu};
    }

    std::vector<long long> cpu_snapshot() const
    {
        std::vector<long long> result;
        result.reserve(cpu_clocks.size());
        for (auto clock : cpu_clocks)
            result.push_back(cpu_ns(clock));
        return result;
    }

    void finish_cpu_window(const std::vector<long long>& start)
    {
        for (size_t i = 0; i < cpu_clocks.size(); ++i)
            workers[i].cpu_ms = (cpu_ns(cpu_clocks[i]) - start[i]) / 1e6;
    }

    size_t size() const { return workers.size(); }
    const std::vector<WorkerStats>& worker_stats() const { return workers; }
    const Timing& stage_timing() const { return timing; }
};
}
#endif
