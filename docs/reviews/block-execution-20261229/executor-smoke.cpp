#include "Machines/kona-local-executor.hpp"
#include <cassert>
#include <iostream>

int main()
{
    cpu_set_t cpu0;
    CPU_ZERO(&cpu0);
    CPU_SET(0, &cpu0);
    assert(sched_setaffinity(0, sizeof(cpu0), &cpu0) == 0);
    KonaLocal::Executor executor({0, 4});
    std::vector<int> owner(17, -1);
    executor.parallel_for(owner.size(), [&](size_t worker, size_t first, size_t last) {
        for (auto i = first; i < last; ++i)
            owner[i] = worker;
    });
    assert(std::count(owner.begin(), owner.end(), 0) == 9);
    assert(std::count(owner.begin(), owner.end(), 1) == 8);
    bool propagated = false;
    try
    {
        executor.parallel_for(2, [](size_t worker, size_t, size_t) {
            if (worker == 1)
                throw std::runtime_error("worker failure");
        });
    }
    catch (const std::runtime_error& error)
    {
        propagated = std::string(error.what()) == "worker failure";
    }
    assert(propagated);
    executor.parallel_for(0, [](size_t, size_t, size_t) { assert(false); });
    executor.parallel_for(1, [](size_t worker, size_t begin, size_t end) {
        assert(worker == 0 && begin == 0 && end == 1);
    });
    assert(executor.stage_timing().stages == 3);
    assert(executor.worker_stats()[0].cpu == 0 && executor.worker_stats()[1].cpu == 4);
    std::cout << "PASS: range split, worker exception, zero/underfilled range, reuse and shutdown\n";
}
