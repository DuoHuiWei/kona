#!/usr/bin/env python3
"""Single-query experiments for Tables 3 and 4. Run inside kona-dev."""
import argparse
import csv
import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import time
import sys

sys.path.insert(0, str(Path.cwd() / 'Scripts'))
from kona_network_validation import check_network

DEFAULT_SCHEMES = ('secknn', 'kona', 'cut-v3')
SCHEMES = (*DEFAULT_SCHEMES, 'constantpp', 'shao')
DATASETS = {3: Path('ConstantPP/data/arcene-data'),
            4: Path('ConstantPP/data/synthetic-n16384-d32-data')}
TIMEOUT = 360
PHASES = ('distance', 'topk', 'vote', 'knn_online')
TABLE4_DETAILS = ('block_cong', 'block_compare', 'scs', 'terminal', 'candidate_collect',
                  'matrix_compare', 'rank_local', 'rank_mask_prepare', 'rank_mask',
                  'block_cong_other', 'terminal_other', 'topk_other', 'online_other')


def fields(line):
    return dict(item.split('=', 1) for item in line.split() if '=' in item)


def selected_line(path, prefix):
    return next(line for line in path.read_text().splitlines() if line.startswith(prefix))


def run_logged(command, path):
    with path.open('w') as log:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=TIMEOUT)


def receive(connection, size):
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise EOFError('party disconnected before completing its response')
        data.extend(chunk)
    return data


def transfer(connection, path, ack):
    size = path.stat().st_size
    connection.sendall(struct.pack('<Q', size))
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            connection.sendall(chunk)
    if receive(connection, 1) != ack:
        raise RuntimeError('wrong party receipt marker')
    return size


def network_snapshot(root, name, profile_log):
    text = ''.join(subprocess.check_output(command, text=True, timeout=15) for command in (
        ['tc', '-s', 'qdisc', 'show', 'dev', 'lo'],
        ['tc', '-s', 'class', 'show', 'dev', 'lo'],
        ['ethtool', '-k', 'lo'],
    ))
    (root / name).write_text(text)
    if profile_log:
        check_network(text, 'wan', 'serialized', profile_log)


def columns(root, party):
    return {item['phase']: item for item in
            (fields(line) for line in (root / f'P{party}.log').read_text().splitlines()
             if line.startswith('BENCH_PHASE '))}


def start_party(table, scheme, party, listen_port, party_port, layout, log, dataset):
    selection = {'secknn': [], 'kona': ['--kona-backend', 'batched-dcf'],
                 'constantpp': ['--secmax-mode', 'paper-local-l2'],
                 'shao': ['--lambda', '512', '--vote-labels', '2'],
                 'cut-v3': ['--block-sizes', layout, '-r', '1', '--warmup', '0']}
    command = [
        './knn-bench.x', '--scheme', 'hybrid' if scheme == 'cut-v3' else scheme,
        '--scope', 'full', '--dataset', str(dataset), '--k', '20' if table == 4 else '5',
        '--network-profile', 'wan',
        '--chunking', 'off', '-p', str(party), '-pn', str(party_port),
        '--table3-client-port', str(listen_port), *selection[scheme],
    ]
    if table == 4:
        command.extend(('--vote-labels', '4'))
    (log.parent / f'P{party}.command').write_text(repr(command) + '\n')
    with log.open('w') as handle:
        return subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT)


def check_table4(phases, plan, generated, consumed, inputs, materials, distance):
    block, matrix, rank, vote = (int(plan[key]) for key in
                                  ('block_cmp', 'matrix_cmp', 'rank_cmp', 'vote_cmp'))
    depth, vote_mul = int(plan['block_depth']), int(plan['vote_mul'])
    expected = {
        'distance': (0, 0, 0),
        'block_compare': (8 * block, depth, 2 * block),
        'scs': (64 * block, depth, 0),
        'block_cong': (72 * block, 2 * depth, 2 * block),
        'matrix_compare': (8 * matrix, 1, 2 * matrix),
        'rank_mask': (8 * rank, 1, 2 * rank),
        'terminal': (8 * (matrix + rank), 2, 2 * (matrix + rank)),
        'vote': (8 * vote + 16 * vote_mul, 6, 2 * vote),
    }
    for name, left, right in (('topk', 'block_cong', 'terminal'), ('knn_online', 'topk', 'vote')):
        expected[name] = tuple(a + b for a, b in zip(expected[left], expected[right]))
    for name, (sent, rounds, calls) in expected.items():
        row = phases[name]
        actual = tuple(int(row[key]) for key in
                       ('sent_bytes', 'exchange_rounds', 'theoretical_rounds', 'dcf_evaluate_calls'))
        if actual != (sent, rounds, rounds, calls):
            raise RuntimeError(f'Table 4 {name} communication does not reconcile: {actual}')
    breakdowns = {
        'block_cong': ('block_compare', 'scs', 'block_cong_other'),
        'terminal': ('candidate_collect', 'matrix_compare', 'rank_local',
                     'rank_mask_prepare', 'rank_mask', 'terminal_other'),
        'topk': ('block_cong', 'terminal', 'topk_other'),
        'knn_online': ('distance', 'topk', 'vote', 'online_other'),
    }
    for parent, stages in breakdowns.items():
        total = float(phases[parent]['online_ms'])
        components = sum(float(phases[stage]['online_ms']) for stage in stages)
        if abs(total - components) > .000001:
            raise RuntimeError(f'Table 4 {parent} time does not reconcile')
    n, d = 16384, 32
    expected_distance = 8 * (2 * n * d + d)
    expected_cmp = 1176 * (block + matrix + rank + vote) + 24 * (4 * block + vote_mul)
    if (distance != expected_distance or materials != expected_cmp + 16 or
            int(generated['cmp_payload_bytes_per_party']) != expected_cmp or
            int(generated['distance_payload_bytes_per_party']) != expected_distance or
            int(generated['and']) != 0 or int(consumed['distance_words']) * 8 != expected_distance or
            inputs != 8 * (n * d + d + n)):
        raise RuntimeError('Table 4 offline or input payload does not reconcile')


def measure(table, scheme, root, profile_log, party_port, dataset):
    root.mkdir()
    network_snapshot(root, 'network-before.log', profile_log)
    timeout = 3300 if scheme == 'shao' else TIMEOUT
    with tempfile.TemporaryDirectory(prefix=f'kona-table{table}-material-') as secret_path, \
            socket.socket() as listener, ExitStack() as cleanup:
        secret = Path(secret_path)
        listener.bind(('127.0.0.1', 0))
        listener.listen(2)
        listener.settimeout(timeout)
        listen_port = listener.getsockname()[1]
        dealer = ['./table3-dealer.x', 'generate', scheme, str(secret), str(dataset)]

        begin = time.monotonic_ns()
        run_logged(dealer, root / 'dealer.log')
        ready = time.monotonic_ns()
        layout = fields(selected_line(root / 'dealer.log', 'layout='))['layout'] if scheme == 'cut-v3' else ''
        parties = []
        connections = {}
        try:
            for party in range(2):
                parties.append(start_party(table, scheme, party, listen_port, party_port,
                                           layout, root / f'P{party}.log', dataset))
            for _ in range(2):
                connection, _ = listener.accept()
                cleanup.enter_context(connection)
                connection.settimeout(timeout)
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                party = receive(connection, 1)[0]
                if party not in (0, 1) or party in connections:
                    raise RuntimeError('invalid dealer party role')
                connections[party] = connection
            connected = time.monotonic_ns()
            with ThreadPoolExecutor(2) as workers:
                def distribute(kind, ack):
                    futures = [workers.submit(transfer, connections[p], secret / f'{kind}-{p}', ack)
                               for p in range(2)]
                    return [future.result() for future in futures]

                materials = distribute('material', b'C' if table == 4 else b'M')
                cmp_received = time.monotonic_ns()
                distance = distribute('distance', b'M') if table == 4 else [0, 0]
                distributed = time.monotonic_ns()
                run_logged(['./table3-dealer.x', 'input', scheme, str(secret), str(dataset)],
                           root / 'client.log')
                inputs_ready = time.monotonic_ns()
                inputs = distribute('input', b'I')
                online_boundary = time.monotonic_ns()

                def result_at(party):
                    share = struct.unpack('<Q', receive(connections[party], 8))[0]
                    return share, time.monotonic_ns()

                futures = [workers.submit(result_at, p) for p in range(2)]
                (first, first_at), (second, second_at) = (future.result() for future in futures)
                label = (first + second) % (1 << 64)
                end = time.monotonic_ns()
            if [process.wait(timeout=20) for process in parties] != [0, 0]:
                raise RuntimeError('party benchmark or accounting failed')
        finally:
            for process in parties:
                if process.poll() is None:
                    process.kill()
                    process.wait()

    network_snapshot(root, 'network-after.log', profile_log)
    generated = fields(selected_line(root / 'dealer.log', 'DEALER_GENERATED '))
    reference = fields(selected_line(root / 'client.log', 'CLIENT_REFERENCE '))
    if label != int(reference['expected_label']):
        raise RuntimeError(f'client label {label} differs from {reference["expected_label"]}')
    elapsed = lambda a, b: (b - a) / 1e6
    report = dict(scheme=scheme, layout=layout, prediction=label, correctness='PASS',
                  dealer_generation_ms=elapsed(begin, ready), server_launch_ms=elapsed(ready, connected),
                  material_distribution_ms=elapsed(connected, distributed),
                  input_prepare_ms=elapsed(distributed, inputs_ready),
                  input_submit_ms=elapsed(inputs_ready, online_boundary),
                  post_input_to_result_ms=elapsed(online_boundary, end),
                  end_to_end_ms=elapsed(begin, end))
    phases = [columns(root, p) for p in range(2)]
    if table == 4:
        plan = fields(selected_line(root / 'dealer.log', 'DEALER_PLAN '))
        report.update(plan)
        report.update(offline_distance_production_ms=generated['distance_ms'],
                      offline_cmp_production_ms=float(generated['dcf_ms']) + float(generated['mul_ms']),
                      offline_dcf_production_ms=generated['dcf_ms'],
                      offline_mul_production_ms=generated['mul_ms'],
                      offline_plan_ms=generated['plan_ms'], offline_staging_ms=generated['staging_ms'],
                      offline_dcf=generated['dcf'], offline_mul=generated['mul'], offline_and=generated['and'],
                      cmp_distribution_ms=elapsed(connected, cmp_received),
                      distance_distribution_ms=elapsed(cmp_received, distributed),
                      cmp_distribution_stages=1, distance_distribution_stages=1)
    label_ready = []
    if table == 3:
        report.update({f'dealer_{key}': generated[key] for key in (
            'dcf', 'mul', 'and', 'and_words', 'nhss_key_ms', 'and_ms', 'shuffle_ms',
            'secmax_cache_ms', 'dcf_ms', 'mul_ms', 'distance_ms', 'input_holder_mask_bytes')})
        encoding = fields(selected_line(root / 'client.log', 'CLIENT_ENCODING '))
        report.update(input_train_encoding_ms=encoding['train_ms'], input_query_encoding_ms=encoding['query_ms'])
    for p in range(2):
        consumed = fields(selected_line(root / f'P{p}.log', 'DEALER_CONSUMED '))
        if any(consumed[key] != generated[key] for key in ('dcf', 'mul')):
            raise RuntimeError('dealer inventory disagrees with party consumption')
        if materials[p] + distance[p] != int(generated['bytes_per_party']):
            raise RuntimeError('dealer payload bytes mismatch')
        if int(consumed['input_bytes']) != inputs[p] or int(consumed['result_words']) != 1:
            raise RuntimeError('client payload bytes mismatch')
        if int(consumed['and_words']) != int(generated['and_words']):
            raise RuntimeError('dealer AND inventory disagrees with party consumption')
        if 'accounting_check=PASS' not in (root / f'P{p}.log').read_text():
            raise RuntimeError('missing online accounting check')
        label_ready.append(int(consumed['label_ready_monotonic_ns']))
        report.update({f'P{p}_material_payload_bytes': materials[p] + distance[p],
                       f'P{p}_input_payload_bytes': inputs[p], f'P{p}_result_payload_bytes': 8})
        if table == 4:
            check_table4(phases[p], plan, generated, consumed, inputs[p], materials[p], distance[p])
            report.update({f'P{p}_cmp_payload_bytes': materials[p] - 16,
                           f'P{p}_distance_payload_bytes': distance[p]})
    for name in PHASES + (TABLE4_DETAILS if table == 4 else ()):
        for p in range(2):
            for metric in ('online_ms', 'sent_bytes', 'exchange_rounds', 'theoretical_rounds',
                           'dcf_evaluate_calls', 'dcf_evaluate_ms'):
                report[f'{name}_P{p}_{metric}'] = phases[p][name][metric]
        report[f'{name}_max_ms'] = max(float(p[name]['online_ms']) for p in phases)
    if any(not online_boundary <= ready_at <= received_at for ready_at, received_at
           in zip(label_ready, (first_at, second_at))):
        raise RuntimeError('result delivery clocks do not close')
    report['result_delivery_ms'] = elapsed(max(label_ready), max(first_at, second_at))
    report['P0_result_delivery_ms'] = elapsed(label_ready[0], first_at)
    report['P1_result_delivery_ms'] = elapsed(label_ready[1], second_at)
    report['last_party_result_ms'] = elapsed(begin, max(first_at, second_at))
    report['client_reconstruct_ms'] = elapsed(max(first_at, second_at), end)
    with (root / 'summary.csv').open('w', newline='') as handle:
        writer = csv.DictWriter(handle, report)
        writer.writeheader()
        writer.writerow(report)
    print(f'{scheme} label={label} correctness=PASS end_to_end_ms={report["end_to_end_ms"]:.3f}', flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--wan-profile-log', type=Path)
    parser.add_argument('--table', type=int, choices=DATASETS, default=3)
    parser.add_argument('--schemes', nargs='+', choices=SCHEMES)
    parser.add_argument('--party-port', type=int, default=27400)
    parser.add_argument('--smoke-dataset', type=Path, help='smaller local fixture for Shao and ConstantPP')
    args = parser.parse_args()
    schemes = args.schemes or (('cut-v3',) if args.table == 4 else DEFAULT_SCHEMES)
    if args.table == 4 and tuple(schemes) != ('cut-v3',):
        parser.error('Table 4 supports one cut-v3 run')
    if args.smoke_dataset and (args.wan_profile_log or args.table != 3 or
                               any(s not in ('shao', 'constantpp') for s in schemes)):
        parser.error('smoke-dataset requires local Table 3 Shao or ConstantPP')
    dataset = args.smoke_dataset or DATASETS[args.table]
    args.output.mkdir(parents=True, exist_ok=False)
    profile_log = args.wan_profile_log.read_text() if args.wan_profile_log else ''
    binaries = ('knn-bench.x', 'table3-dealer.x')
    fingerprinted = [*map(Path, binaries), *sorted(dataset.iterdir())]
    (args.output / 'identities.sha256').write_text(''.join(
        f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {path}\n'
        for path in fingerprinted if path.is_file()))
    (args.output / 'network-mode.txt').write_text(
        ('wan-serialized\n' + profile_log) if profile_log else 'local-smoke\n')
    with (args.output / f'table{args.table}.csv').open('w', newline='') as csv_file:
        writer = None
        for index, scheme in enumerate(schemes):
            row = measure(args.table, scheme, args.output / scheme, profile_log, args.party_port + 10 * index, dataset)
            if writer is None:
                writer = csv.DictWriter(csv_file, row)
                writer.writeheader()
            writer.writerow(row)
            csv_file.flush()


if __name__ == '__main__':
    main()
