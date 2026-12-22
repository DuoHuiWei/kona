#ifndef KONA_TABLE3_EXTRA_MATERIAL_HPP
#define KONA_TABLE3_EXTRA_MATERIAL_HPP

#include "Machines/kona-nhss-cong-pipeline.hpp"
#include "ConstantPP/constantpp-types.hpp"
#include "offline-online-exp/table3-session.hpp"

namespace KonaTable3
{
constexpr unsigned nhss_lambda = 512;
constexpr size_t nhss_mod_bytes = nhss_lambda / 8;
constexpr size_t nhss_share_bytes = (nhss_lambda + 64 + 1 + 7) / 8;

inline void pack_integer(octetStream& out, const mpz_class& value, size_t width)
{
    const size_t encoded = value == 0 ? 0 : (mpz_sizeinbase(value.get_mpz_t(), 2) + 7) / 8;
    if (value < 0 || encoded > width)
        throw std::runtime_error("NHSS integer exceeds the field width");
    auto* bytes = out.append(width);
    std::fill_n(bytes, width, octet(0));
    size_t written = 0;
    mpz_export(bytes, &written, -1, 1, 0, 0, value.get_mpz_t());
    if (written != encoded)
        throw std::runtime_error("NHSS integer serialization failed");
}

inline mpz_class load_integer(octetStream& in, size_t width)
{
    mpz_class out;
    mpz_import(out.get_mpz_t(), width, -1, 1, 0, 0, in.consume(width));
    return out;
}

inline void pack_public(octetStream& out, const KonaNhss::PublicKey& key)
{
    pack_integer(out, key.N, nhss_mod_bytes);
    pack_integer(out, key.g, 2 * nhss_mod_bytes);
    pack_integer(out, key.pk, 2 * nhss_mod_bytes);
}

inline KonaNhss::PublicKey load_public(octetStream& buffer)
{
    KonaNhss::PublicKey key;
    key.N = load_integer(buffer, nhss_mod_bytes);
    key.N2 = key.N * key.N;
    key.g = load_integer(buffer, 2 * nhss_mod_bytes);
    key.pk = load_integer(buffer, 2 * nhss_mod_bytes);
    if (mpz_sizeinbase(key.N.get_mpz_t(), 2) != nhss_lambda)
        throw std::runtime_error("wrong NHSS modulus width");
    return key;
}

inline void pack_data(octetStream& buffer, const KonaNhss::DataShare& share)
{
    buffer.store_int(share.x_share, 8);
    pack_integer(buffer, share.s_share, nhss_share_bytes);
    buffer.store_int(share.x2_share, 8);
}

inline void pack_query(octetStream& buffer, const KonaNhss::QueryShare& query)
{
    buffer.store_int(query.y2_share, 8);
    pack_integer(buffer, query.token.a, 2 * nhss_mod_bytes);
    pack_integer(buffer, query.token.b, 2 * nhss_mod_bytes);
}

inline void receive_nhss(size_t n, size_t d, size_t and_words,
        std::vector<KonaNhssCongPipeline::RecordShare>& database,
        std::vector<KonaNhss::QueryShare>& query, KonaNhss::PublicKey& pub)
{
    auto& material = active->auxiliary();
    pub = load_public(material);
    active->load_and(and_words);
    auto& in = active->submitted();
    database.resize(n);
    for (auto& row : database)
    {
        row.coordinates.resize(d);
        for (auto& coordinate : row.coordinates)
        {
            coordinate.x_share = in.get_int(8);
            coordinate.s_share = load_integer(in, nhss_share_bytes);
            coordinate.x2_share = in.get_int(8);
        }
    }
    query.resize(d);
    for (auto& item : query)
    {
        item.y2_share = in.get_int(8);
        item.token.a = load_integer(in, 2 * nhss_mod_bytes);
        item.token.b = load_integer(in, 2 * nhss_mod_bytes);
    }
    for (auto& row : database)
        row.payload_share.unpack(in);
}

inline ConstantPP::ShufflePartyMaterial receive_shuffle(size_t n)
{
    auto& in = active->auxiliary();
    ConstantPP::ShufflePartyMaterial material;
    std::vector<bool> seen(n, false);
    for (size_t i = 0; i < n; ++i)
    {
        const size_t index = in.get_int(4);
        if (index >= n || seen[index])
            throw std::runtime_error("invalid dealer shuffle permutation");
        seen[index] = true;
        material.permutation.push_back(index);
    }
    for (auto* pair : {&material.a_share, &material.b_share})
    {
        pair->assign(2, std::vector<Ring>(n));
        for (auto& column : *pair)
            for (auto& word : column)
                word.unpack(in);
    }
    return material;
}

struct AdditiveInputs
{
    std::vector<std::vector<Ring>> database;
    std::vector<Ring> query, labels;
};

inline AdditiveInputs receive_additive(size_t n, size_t d)
{
    AdditiveInputs result;
    result.database.assign(n, std::vector<Ring>(d));
    result.query.resize(d);
    result.labels.resize(n);
    for (auto& row : result.database)
        for (auto& value : row)
            value = active->next_input();
    for (auto& value : result.query)
        value = active->next_input();
    for (auto& value : result.labels)
        value = active->next_input();
    return result;
}
}
#endif
