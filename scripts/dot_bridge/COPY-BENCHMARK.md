# Copy throughput over delayed loopback

Two Linux endpoint processes copied 64 MiB of random data through a third process implementing the rendezvous Worker's WebSocket pairing. Each trial used an empty destination. The relay scheduled each frame for delivery 50 ms later in each direction, allowing frames to be in flight together. The private network namespace accepted loopback setup, but its kernel lacked the `netem` queue discipline.

| Streams | Wall time for three copies (s) | Median throughput (Mbit/s) |
| ---: | --- | ---: |
| 1 | 8.505, 8.237, 8.336 | 64.4 |
| 4 | 2.803, 2.855, 3.010 | 188.0 |
| 8 | 1.982, 2.244, 1.911 | 270.9 |
| 16 | 1.358, 1.580, 1.296 | 395.4 |

Timing starts before packaging and launching the helpers and ends after both exit. It includes the end-to-end TLS handshake, piece verification, disk sync and rename. The benchmark checks the whole-file SHA-256 separately after each copy. It excludes SSH login, mint and revoke calls, and public-network scheduling. Reproduce from this directory with `.venv/bin/python tests/bench_compute_copy.py`.

For context, the supplied field measurements cover different paths. The fleet's own relay sent a guest file to an outside host at 125 Mbit/s on one stream and 252 Mbit/s on eight. Between PC and container, the product rendezvous route delivered 4.2 and 8.4 MB/s on one and eight streams, and the portal delivered 1.97 and 5.1 MB/s. Between leases, podnet relay delivered 6.3–6.6 MB/s on one and 19–22 MB/s on sixteen. Live throughput for `compute copy` is unmeasured.
