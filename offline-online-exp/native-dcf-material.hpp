#ifndef KONA_NATIVE_DCF_MATERIAL_HPP
#define KONA_NATIVE_DCF_MATERIAL_HPP

#include "Math/Z2k.hpp"
#include "Tools/random.h"
#include <array>
#include <vector>

namespace KonaDealerDcf
{
using Ring = Z2<64>;
constexpr int depth = 64;
constexpr size_t record_bytes = 3 * 8 + depth * (2 * 8 + 2);

struct Node
{
    uint64_t scw = 0, vcw = 0;
    uint8_t tcw0 = 0, tcw1 = 0;
};

struct Key
{
    Ring mask_share;
    uint64_t seed = 0, final_word = 0;
    std::array<Node, depth> nodes;
};

inline std::array<octet, 16> encode_seed(uint64_t value)
{
    std::array<octet, 16> result{};
    for (int i = 15; i >= 8; --i)
    {
        result[i] = octet(value);
        value >>= 8;
    }
    return result;
}

inline void pack(octetStream& stream, const Key& key)
{
    key.mask_share.pack(stream);
    Ring(key.seed).pack(stream);
    for (const auto& node : key.nodes)
    {
        Ring(node.scw).pack(stream);
        Ring(node.vcw).pack(stream);
        stream.store_int(node.tcw0, 1);
        stream.store_int(node.tcw1, 1);
    }
    Ring(key.final_word).pack(stream);
}

inline Key unpack(octetStream& stream)
{
    Key key;
    key.mask_share.unpack(stream);
    key.seed = stream.get<Ring>().get_limb(0);
    for (auto& node : key.nodes)
    {
        node.scw = stream.get<Ring>().get_limb(0);
        node.vcw = stream.get<Ring>().get_limb(0);
        node.tcw0 = stream.get_int(1);
        node.tcw1 = stream.get_int(1);
        if (node.tcw0 > 1 || node.tcw1 > 1)
            throw std::runtime_error("invalid native DCF control word");
    }
    key.final_word = stream.get<Ring>().get_limb(0);
    return key;
}

inline void write_evaluator_key(std::ostream& out, const Key& key)
{
    out << key.seed << ' ';
    for (const auto& node : key.nodes)
        out << node.scw << ' ' << node.vcw << ' ' << int(node.tcw0) << ' ' << int(node.tcw1) << ' ';
    out << key.final_word << ' ';
}

// Port the existing gen_fake_dcf tree expansion and corrections to ring
// words. Fresh masks require processing all 64 bits. The legacy fixture
// format and its 63-level evaluator branch remain supported separately.
inline std::array<Key, 2> generate(PRNG& random)
{
    struct Branch { uint8_t control; uint64_t value, seed; };
    struct State { uint64_t seed; uint8_t control; };
    std::array<Key, 2> keys;
    const auto alpha = random.get_word();
    keys[0].mask_share = Ring(random.get_word());
    keys[1].mask_share = Ring(alpha) - keys[0].mask_share;
    std::array<State, 2> path{{{random.get_word(), 0}, {random.get_word(), 1}}};
    PRNG expand;
    const auto convert = [&](uint64_t seed) {
        expand.SetSeed(encode_seed(seed).data());
        return expand.get_word();
    };
    for (int party = 0; party < 2; ++party)
        keys[party].seed = path[party].seed;
    uint64_t accumulator = 0;
    for (int i = 0; i < depth; ++i)
    {
        const int keep = (alpha >> (depth - i - 1)) & 1;
        const int lose = 1 ^ keep;
        std::array<std::array<Branch, 2>, 2> child;
        for (int party = 0; party < 2; ++party)
        {
            expand.SetSeed(encode_seed(path[party].seed).data());
            for (auto& branch : child[party])
                branch = {uint8_t(expand.get_uchar() & 1), expand.get_word(), expand.get_word()};
        }
        const bool negate = path[1].control != 0;
        const auto signed_word = [negate](uint64_t word) { return negate ? uint64_t(0) - word : word; };
        Node node;
        node.scw = child[0][lose].seed ^ child[1][lose].seed;
        node.vcw = signed_word(convert(child[1][lose].value) - convert(child[0][lose].value)
                - accumulator + keep);
        node.tcw0 = child[0][0].control ^ child[1][0].control ^ keep ^ 1;
        node.tcw1 = child[0][1].control ^ child[1][1].control ^ keep;
        const auto chosen0 = convert(child[0][keep].value);
        const auto chosen1 = convert(child[1][keep].value);
        accumulator += chosen0 - chosen1 + signed_word(node.vcw);
        for (int party = 0; party < 2; ++party)
        {
            keys[party].nodes[i] = node;
            const bool correct = path[party].control != 0;
            path[party] = {child[party][keep].seed ^ (correct ? node.scw : 0),
                uint8_t(child[party][keep].control ^ (correct ? (keep ? node.tcw1 : node.tcw0) : 0))};
        }
    }
    const auto final0 = convert(path[0].seed);
    const auto final1 = convert(path[1].seed);
    const auto final_word = final1 - final0 - accumulator;
    keys[0].final_word = keys[1].final_word = path[1].control ? -final_word : final_word;
    return keys;
}

struct Cursor
{
    std::vector<Key> keys;
    size_t used = 0;

    const Key* take(size_t count)
    {
        if (count > keys.size() - used)
            throw std::runtime_error("dealer DCF inventory exhausted");
        auto batch = keys.data() + used;
        used += count;
        return batch;
    }
};

inline thread_local Cursor* active = nullptr;
}
#endif
