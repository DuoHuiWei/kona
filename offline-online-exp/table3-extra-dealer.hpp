#ifndef KONA_TABLE3_EXTRA_DEALER_HPP
#define KONA_TABLE3_EXTRA_DEALER_HPP

#include "offline-online-exp/table3-extra-material.hpp"
#include "ConstantPP/data-loader.hpp"
#include "ConstantPP/sec-shuffle.hpp"

namespace KonaTable3
{
// Keep NHSS arithmetic unchanged and supply its sampling operations from the
// existing independently seeded Kona PRNG instead of a reproducible MT seed.
class NhssRandom
{
    PRNG& random;
public:
    explicit NhssRandom(PRNG& source) : random(source) {}

    mpz_class get_z_bits(size_t bits)
    {
        std::array<octet, 2 * nhss_mod_bytes> bytes;
        const size_t count = (bits + 7) / 8;
        if (count > bytes.size())
            throw std::runtime_error("NHSS randomness request exceeds benchmark width");
        mpz_class out;
        if (!count)
            return out;
        random.get_octets(bytes.data(), count);
        if (bits % 8)
            bytes[count - 1] &= octet((1u << (bits % 8)) - 1);
        mpz_import(out.get_mpz_t(), count, -1, 1, 0, 0, bytes.data());
        return out;
    }

    mpz_class get_z_range(const mpz_class& limit)
    {
        if (limit <= 0)
            throw std::runtime_error("NHSS randomness requires a positive limit");
        const mpz_class max = limit - 1;
        const size_t bits = mpz_sizeinbase(max.get_mpz_t(), 2);
        mpz_class value;
        do
            value = get_z_bits(bits);
        while (value >= limit);
        return value;
    }
};

inline void pack_shuffle(octetStream& out, const ConstantPP::ShufflePartyMaterial& material)
{
    for (auto index : material.permutation)
        out.store_int(index, 4);
    for (const auto* share : {&material.a_share, &material.b_share})
        for (const auto& column : *share)
            for (const auto& word : column)
                word.pack(out);
}

inline void generate_and(std::array<octetStream, 2>& payload, size_t words, PRNG& random)
{
    for (size_t i = 0; i < words; ++i)
    {
        const auto a = random.get_word(), b = random.get_word();
        for (auto word : {a, b, a & b})
        {
            const auto mask = random.get_word();
            payload[0].store_int(mask, 8);
            payload[1].store_int(mask ^ word, 8);
        }
    }
}
}
#endif
