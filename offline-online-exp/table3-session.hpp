#ifndef KONA_TABLE3_SESSION_HPP
#define KONA_TABLE3_SESSION_HPP

#include "native-dcf-material.hpp"
#include <arpa/inet.h>
#include <netinet/tcp.h>
#include <unistd.h>
#include <iostream>
#include <time.h>

namespace KonaTable3
{
using Ring = Z2<64>;
using Triple = std::array<Ring, 3>;
using PackedAnd = std::array<uint64_t, 3>;
// Table 4 sends its 126,255 DCF records and 498,931 triples in one frame.
constexpr size_t frame_limit = 192ULL * 1024 * 1024;

class Socket
{
    int fd;
public:
    explicit Socket(int port) : fd(::socket(AF_INET, SOCK_STREAM, 0))
    {
        sockaddr_in address{};
        address.sin_family = AF_INET;
        address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        address.sin_port = htons(port);
        if (fd < 0 || ::connect(fd, reinterpret_cast<sockaddr*>(&address), sizeof(address)) != 0)
        {
            if (fd >= 0)
                ::close(fd);
            throw std::runtime_error("cannot connect to Table 3 coordinator");
        }
        const int on = 1;
        if (::setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &on, sizeof(on)) != 0)
        {
            ::close(fd);
            throw std::runtime_error("cannot configure Table 3 socket");
        }
    }
    Socket(const Socket&) = delete;
    ~Socket() { ::close(fd); }
    void control(octet code) { ::send(fd, &code, size_t(1)); }
    void write(octetStream& value) { ::send(fd, value.get_data(), value.get_length()); }

    octetStream frame()
    {
        size_t count;
        ::receive(fd, count, 8);
        if (count > frame_limit)
            throw std::runtime_error("dealer frame exceeds the supported limit");
        octetStream data(count);
        ::receive(fd, data.append(count), count);
        return data;
    }
};

class Session;
inline thread_local Session* active = nullptr;

class Session
{
    Socket client;
    KonaDealerDcf::Cursor dcf;
    std::vector<Triple> triples;
    std::vector<PackedAnd> and_triples;
    size_t used_and = 0;
    octetStream distance, input;
    size_t used_triples = 0;
    size_t distance_words = 0, input_words = 0;
public:
    Session(int port, int party) : client(port)
    {
        client.control(party);
        auto materials = client.frame();
        if (materials.get_length() < 16)
            throw std::runtime_error("missing dealer inventory header");
        const size_t key_count = materials.get_int(8);
        const size_t triple_count = materials.get_int(8);
        if (key_count > 126255 || triple_count > 498931 ||
                16 + key_count * KonaDealerDcf::record_bytes + triple_count * 24 >
                    materials.get_length())
            throw std::runtime_error("invalid dealer inventory");
        dcf.keys.reserve(key_count);
        for (size_t i = 0; i < key_count; ++i)
            dcf.keys.push_back(KonaDealerDcf::unpack(materials));
        triples.resize(triple_count);
        for (auto& triple : triples)
            for (auto& word : triple)
                word.unpack(materials);
        if (materials.done())
        {
            // Table 4 measures this separate delivery through its receipt.
            client.control('C');
            distance = client.frame();
        }
        else
            distance = std::move(materials);
        client.control('M');
        input = client.frame();
        client.control('I');
        active = this;
        KonaDealerDcf::active = &dcf;
    }
    Session(const Session&) = delete;
    ~Session()
    {
        active = nullptr;
        KonaDealerDcf::active = nullptr;
    }
    const Triple* take_triples(size_t count)
    {
        if (count > triples.size() - used_triples)
            throw std::runtime_error("Table 3 MUL inventory exhausted");
        auto batch = triples.data() + used_triples;
        used_triples += count;
        return batch;
    }
    octetStream& auxiliary() { return distance; }
    octetStream& submitted() { return input; }

    void load_and(size_t words)
    {
        and_triples.resize(words);
        for (auto& triple : and_triples)
            for (auto& word : triple)
                word = distance.get_int(8);
    }
    const PackedAnd* take_and(size_t count)
    {
        if (count > and_triples.size() - used_and)
            throw std::runtime_error("dealer AND inventory exhausted");
        const auto* batch = and_triples.data() + used_and;
        used_and += count;
        return batch;
    }

    Ring next_distance()
    {
        ++distance_words;
        return distance.get<Ring>();
    }
    Ring next_input()
    {
        ++input_words;
        return input.get<Ring>();
    }
    void finish(const Ring& label)
    {
        timespec ready{};
        if (clock_gettime(CLOCK_MONOTONIC, &ready) != 0)
            throw std::runtime_error("cannot read result timestamp");
        const uint64_t ready_ns = uint64_t(ready.tv_sec) * 1000000000 + ready.tv_nsec;
        if (dcf.used != dcf.keys.size() || used_triples != triples.size() ||
                used_and != and_triples.size() ||
                !distance.done() || !input.done())
            throw std::runtime_error("Table 3 run did not consume the full inventory");
        octetStream result;
        label.pack(result);
        client.write(result);
        std::cout << "DEALER_CONSUMED dcf=" << dcf.used << " mul=" << used_triples
                  << " distance_words=" << distance_words << " input_words=" << input_words
                  << " and_words=" << used_and << " input_bytes=" << input.get_length()
                  << " result_words=1 label_ready_monotonic_ns=" << ready_ns << '\n';
    }
};

template<class Party>
void provision_sec_knn(Party& party, size_t n, size_t d)
{
    party.m_train_additive_share_vec.assign(n, std::vector<Ring>(d));
    party.m_test_additive_share_vec.assign(1, std::vector<Ring>(d));
    for (auto& row : party.m_train_additive_share_vec)
        for (auto& column : row)
            column = active->next_input();
    for (auto& column : party.m_test_additive_share_vec[0])
        column = active->next_input();
    for (size_t i = 0; i < n; ++i)
        party.m_ESD_vec[i][1] = active->next_input();
}

template<class Party>
void provision_kona(Party& party, size_t n, size_t d)
{
    party.m_train_aby2_share_vec.resize(n);
    party.m_test_aby2_share_vec.resize(1);
    party.m_test_aby2_share_vec[0].resize(d);
    for (auto& column : party.m_test_aby2_share_vec[0])
        column[1] = active->next_distance();
    party.m_Test_Triples.assign(n, std::vector<Ring>(d));
    for (size_t i = 0; i < n; ++i)
    {
        auto& row = party.m_train_aby2_share_vec[i];
        row.resize(d);
        for (size_t j = 0; j < d; ++j)
        {
            row[j][0] = active->next_input();
            row[j][1] = active->next_distance();
            party.m_Test_Triples[i][j] = active->next_distance();
        }
    }
    for (auto& column : party.m_test_aby2_share_vec[0])
        column[0] = active->next_input();
    for (size_t i = 0; i < n; ++i)
        party.m_ESD_vec[i][1] = active->next_input();
}

template<class Right, class Left>
void multiply(size_t count, Left left, Right right, std::vector<Ring>& result,
        RealTwoPartyPlayer* player)
{
    auto triples = active->take_triples(count);
    octetStream local, peer;
    for (size_t i = 0; i < count; ++i)
    {
        (left(i) - triples[i][0]).pack(local);
        (right(i) - triples[i][1]).pack(local);
    }
    player->exchange_concurrent(local, peer);
    result.resize(count);
    for (size_t i = 0; i < count; ++i)
    {
        const auto& [a, b, c] = triples[i];
        auto e = left(i) - a + peer.get<Ring>();
        auto f = right(i) - b + peer.get<Ring>();
        result[i] = f * a + e * b + c;
        if (player->my_num())
            result[i] += e * f;
    }
}
}
#endif
