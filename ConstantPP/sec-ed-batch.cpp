#include "sec-ed-batch.hpp"

#include <stdexcept>

#include "constantpp-comm.hpp"
#include "offline-online-exp/table3-session.hpp"

namespace ConstantPP
{

std::vector<Ring> sec_ed_batch_n_dim(
        RealTwoPartyPlayer* player,
        int playerno,
        const std::vector<Ring>& query_share,
        const std::vector<std::vector<Ring>>& database_share,
        const SecEdPartyMaterial& material,
        ProtocolStats* stats)
{
    if (!player)
        throw std::invalid_argument("ConstantPP Batch SecED: null RealTwoPartyPlayer");
    if (playerno != 0 && playerno != 1)
        throw std::invalid_argument("ConstantPP Batch SecED: playerno must be 0 or 1");

    const std::size_t n = database_share.size();
    const std::size_t m = query_share.size();

    for (const auto& row : database_share)
    {
        if (row.size() != m)
            throw std::invalid_argument("ConstantPP Batch SecED: dimension mismatch");
    }

    std::vector<Ring> e_local;
    e_local.reserve(n * m);
    std::vector<SecEdPartyMaterial> fresh;
    if (KonaTable3::active)
    {
        fresh.resize(n * m);
        for (auto& pair : fresh)
        {
            pair.a_share = KonaTable3::active->next_distance();
            pair.c_share = KonaTable3::active->next_distance();
        }
    }
    for (std::size_t i = 0; i < n; ++i)
    {
        for (std::size_t j = 0; j < m; ++j)
        {
            const auto& pair = fresh.empty() ? material : fresh[i * m + j];
            e_local.push_back(database_share[i][j] - query_share[j] - pair.a_share);
        }
    }

    std::vector<Ring> e_peer;
    // Both local vectors are ready; the shared helper sends and receives
    // concurrently and preserves one logical exchange and all payload bytes.
    exchange_ring_vector(player, e_local, e_peer, stats);
    if (stats)
        ++stats->logical_rounds;

    std::vector<Ring> distance_share(n, Ring(0));
    const Ring two(2);

    for (std::size_t i = 0; i < n; ++i)
    {
        Ring acc(0);
        for (std::size_t j = 0; j < m; ++j)
        {
            const std::size_t flat = i * m + j;
            const Ring e = e_local[flat] + e_peer[flat];
            const auto& pair = fresh.empty() ? material : fresh[flat];
            const Ring cross = two * e * pair.a_share;

            if (playerno == 0)
                acc += e * e + cross + pair.c_share;
            else
                acc += cross + pair.c_share;
        }
        distance_share[i] = acc;
    }

    return distance_share;
}

} // namespace ConstantPP
