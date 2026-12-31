#define main unused_block_process_entry
#include "kona-block-process-bench.cpp"
#undef main

namespace
{
constexpr int process_cap = 4;

struct LocalBlock
{
    int number;
    Plan front_only;
    Fixture fixture;
    vector<vector<int>> levels;

    static Plan prepare_block(int n, int k, int offset, int size)
    {
        Plan p;
        p.blocks.plan.n = n;
        p.blocks.plan.k = k;
        append_cong_block(p.blocks.plan, offset, size);
        return p;
    }

    LocalBlock(int n, int k, int offset, int size, int number, int party) :
        number(number), front_only(prepare_block(n,k,offset,size)),
        fixture(n,block(),party,false), levels(local_levels(front_only,0))
    {
    }

    const BlockPlan& block() const { return front_only.blocks.plan.blocks[0]; }
};

struct BlockRun
{
    Window timings;
    int number = -1;
    std::vector<std::pair<size_t,Backend>> backend_by_layer;
};

struct Trial
{
    std::vector<BlockRun> blocks;
    Window terminal;
    Backend matrix_backend = Backend::AUTO;
    Backend mask_backend = Backend::AUTO;
};

void block_work(const LocalBlock& own, vector<Pair>& work, RealTwoPartyPlayer& player,
        KonaDcfCompare::Compare64<64>& dcf, BlockRun& entry, size_t front_cutoff)
{
    auto& result=entry.timings;
    entry.backend_by_layer.reserve(own.levels.size());
    for (const auto& indices : own.levels)
    {
        if (indices.empty())
            continue;
        vector<Ring> bits(indices.size());
        const auto width=indices.size()/2;
        const auto backend=width>front_cutoff ? Backend::PCR : Backend::DCF;
        entry.backend_by_layer.emplace_back(width,backend);
        result.block.batch(width, backend, player, dcf, [&] {
            if (backend == Backend::DCF)
                dcf.compare_in_vec(work, indices, bits, true);
            else
                KonaPcrCompare::pcr_compare_in_vec_l2(work,indices,bits,true,&player);
        });
        result.block.batch(indices.size()/2, Backend::AUTO, player, dcf, [&] {
            KonaCongKonaAdapter::ss_vec_kona_l2<64>(work, indices, bits, &player);
        });
    }
    result.block_finished = now_ns();
    const auto& block = own.block();
    result.candidates.reserve(block.keep);
    for (int i=0; i<block.keep; ++i)
        result.candidates.push_back(work.at(block.network.output_wires.at(i)));
    result.candidate_local_ns = now_ns()-result.block_finished;
}

Trial execute(const vector<LocalBlock>& own, const Plan* global, const vector<int>& layout,
        int k, int slot, const string& profile, size_t front_cutoff, size_t terminal_cutoff,
        const vector<int>& ipc, const Control& control,
        RealTwoPartyPlayer& player, KonaDcfCompare::Compare64<64>& dcf)
{
    Trial result;
    vector<vector<Pair>> prepared;
    for (const auto& block : own)
        prepared.push_back(block.fixture.shares);
    vector<Pair> all;
    if (global)
    {
        all.reserve(global->terminal.input_count);
        result.terminal.inbox.reserve(layout.size());
    }
    for (int base=0; base<int(layout.size()); base+=process_cap)
    {
        const auto release = control.barrier();
        wait_until(release);
        if (base+slot<int(layout.size()))
        {
            dcf.reset_stats();
            auto& entry = result.blocks.emplace_back();
            entry.number = base+slot;
            auto& r = entry.timings;
            r.release = release;
            r.started = now_ns();
            const int index = base/process_cap;
            block_work(own.at(index), prepared.at(index), player, dcf, entry, front_cutoff);
            const auto collected = now_ns();
            if (slot)
                send_candidates(ipc.at(0),r.candidates);
            else
            {
                auto add = [&](vector<Pair> part) {
                    all.insert(all.end(),part.begin(),part.end());
                    result.terminal.inbox.push_back(std::move(part));
                };
                add(r.candidates);
                for (int j=1; j<std::min(process_cap,int(layout.size())-base); ++j)
                    add(receive_candidates(ipc.at(j-1),std::min(layout[base+j],k),r.ipc_wait_ns));
            }
            r.candidates_ready = now_ns();
            r.ipc_ns = r.candidates_ready-collected;
            r.finished = r.candidates_ready;
        }
        // Entering the next barrier certifies this wave's candidates are collected.
    }
    const auto pcm_release = control.barrier();
    if (global)
    {
        auto& terminal = result.terminal;
        terminal.release = pcm_release;
        terminal.pcm_started = now_ns();
        dcf.reset_stats();
        Policy policy;
        policy.threshold_override=terminal_cutoff;
        auto measured = [&](const char* phase, size_t, size_t width, Backend backend, auto operation) {
            const bool mask = std::string_view(phase)=="rank_mask";
            auto& metric = mask ? terminal.pcm : terminal.block;
            (mask ? result.mask_backend : result.matrix_backend) = backend;
            metric.batch(width,backend,player,dcf,operation);
        };
        auto local = [&](const char*, auto operation) {
            const auto start = now_ns();
            operation();
            terminal.pcm_local_ns += now_ns()-start;
        };
        terminal.output=execute_candidates(std::move(all),*global,profile,policy,dcf,&player,measured,local);
        terminal.finished=now_ns();
        if (terminal.block.comparisons != global->terminal.matrix_comparators ||
                terminal.pcm.comparisons != global->terminal.mask_comparators)
            throw std::runtime_error("terminal count mismatch");
    }
    control.barrier();
    return result;
}

void emit(const char* name, const Trial& trial, bool coordinator)
{
    for (const auto& r : trial.blocks)
    {
        std::cout << "WAVE_BLOCK block=" << r.number << " wave=" << r.number/process_cap
                  << " window=" << name << " candidate_share_checksum="
                  << share_digest(r.timings.candidates) << '\n';
        print_window(name,r.timings);
        for (size_t layer=0;layer<r.backend_by_layer.size();++layer)
        {
            auto [width,backend]=r.backend_by_layer[layer];
            std::cout << "WAVE_LAYER window=" << name << " block=" << r.number << " layer=" << layer
                      << " width=" << width << " backend=" << (backend==Backend::DCF ? "dcf" : "ppc") << '\n';
        }
    }
    if (coordinator)
    {
        const auto& t = trial.terminal;
        std::cout << "WAVE_TERMINAL window=" << name << " release_ns=" << t.release
                  << " start_ns=" << t.pcm_started << " stop_ns=" << t.finished
                  << " pcm_local_ns=" << t.pcm_local_ns << " active=" << !t.output.mask.empty() << '\n';
        for (size_t i=0;i<t.inbox.size();++i)
            std::cout << "WAVE_INBOX window=" << name << " block=" << i
                      << " share_checksum=" << share_digest(t.inbox[i]) << '\n';
        auto terminal_stage = [&](const char* step, const Metrics& metric, Backend backend) {
            const char* name_backend = backend==Backend::DCF ? "dcf" :
                    (backend==Backend::AUTO ? "none" : "ppc");
            std::cout << "WAVE_BACKEND window=" << name << " step=" << step
                      << " backend=" << name_backend << '\n';
            print_metrics(name,step,metric);
        };
        terminal_stage("matrix",t.block,trial.matrix_backend);
        terminal_stage("mask",t.pcm,trial.mask_backend);
    }
}

int run_waves(int argc, char** argv)
{
    if (argc<14 || prctl(PR_SET_PDEATHSIG,SIGKILL) || getppid()!=positive(argv[1]))
        throw std::runtime_error("missing wave supervisor");
    std::signal(SIGPIPE,SIG_IGN);
    const int party=std::stoi(argv[2]),slot=std::stoi(argv[3]),cpu=std::stoi(argv[4]);
    const int port=positive(argv[5]),k=positive(argv[6]);
    const auto layout=explicit_layout(argv[7]);
    const string profile=argv[8];
    auto parse_cutoff = [&](int i) {
        return std::string_view(argv[i])=="0" ? std::numeric_limits<size_t>::max() : size_t(positive(argv[i]));
    };
    const size_t front_cutoff=parse_cutoff(11),terminal_cutoff=parse_cutoff(12);
    const int active=std::min(process_cap,int(layout.size()));
    if (slot<0 || slot>=active || layout.size()>process_cap || KonaTable3::active || KonaDealerDcf::active)
        throw std::invalid_argument("invalid wave worker shape");
    const int n=std::accumulate(layout.begin(),layout.end(),0);
    const Control control{positive(argv[9]),positive(argv[10]),uint8_t(2*slot+party)};
    vector<int> ipc;
    for (int i=13;i<argc;++i)
        if (std::string_view(argv[i])!="none")
            ipc.push_back(positive(argv[i]));
    if (ipc.size()!=size_t(slot?1:active-1))
        throw std::invalid_argument("invalid same-party candidate IPC");
    const auto setup=now_ns();
    bind_worker(party,slot,cpu);
    KonaBenchConfig::ScopedChunking chunks(false);
    std::unique_ptr<Plan> global;
    if (!slot)
        global=std::make_unique<Plan>(prepare(n,k,layout));
    vector<LocalBlock> own;
    int offset=0;
    for (size_t b=0;b<layout.size();++b)
    {
        if (int(b)%process_cap==slot)
            own.emplace_back(n,k,offset,layout[b],b,party);
        offset+=layout[b];
    }
    Names names;
    Server::start_networking(names,party,2,"127.0.0.1",port,Names::DEFAULT_PORT);
    RealTwoPartyPlayer player(names,1-party,0);
    KonaDcfCompare::Compare64<64> dcf(&player,party);
    dcf.enable_correction_timing();
    std::cout << std::setprecision(17) << "WAVE_WORKER pid=" << getpid() << " party=" << party
              << " slot=" << slot << " cpu=" << sched_getcpu() << " listener_pair=" << port
              << " setup_ns=" << now_ns()-setup << " front_cutoff=" << front_cutoff << " terminal_cutoff=" << terminal_cutoff << '\n';
    const auto warm=execute(own,global.get(),layout,k,slot,profile,front_cutoff,terminal_cutoff,ipc,control,player,dcf);
    const auto formal=execute(own,global.get(),layout,k,slot,profile,front_cutoff,terminal_cutoff,ipc,control,player,dcf);
    for (size_t i=0;i<own.size();++i)
    {
        const auto& b=own[i];
        const auto rows=replay_block(b.block(),b.fixture.distances);
        for (const auto* trial : {&warm,&formal})
        {
            const auto& r=trial->blocks.at(i);
            if (r.number!=b.number || r.timings.block.comparisons!=comparator_count(b.block().network))
                throw std::runtime_error("block count mismatch");
            verify_candidates(r.timings.candidates,rows,b.fixture.distances,player);
        }
        std::cout << "WAVE_CHECK block=" << b.number << " local_candidates=PASS\n";
    }
    if (global)
    {
        verify_pcm(warm.terminal,*global,own[0].fixture.distances,party,player,"warmup");
        verify_pcm(formal.terminal,*global,own[0].fixture.distances,party,player,"formal");
    }
    emit("warmup",warm,!slot);
    emit("formal",formal,!slot);
    std::cout << "WAVE_EXIT correctness=PASS" << std::endl;
    return 0;
}
}

int main(int argc,char** argv)
try { return run_waves(argc,argv); }
catch (const std::exception& e)
{
    std::cerr << "error=" << e.what() << std::endl;
    return 1;
}
