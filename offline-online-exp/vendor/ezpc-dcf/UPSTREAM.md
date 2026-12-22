# Microsoft EzPC DCF

The DCF implementation comes from the [Microsoft EzPC FSS source](https://github.com/mpc-msri/EzPC/tree/master/FSS/src). The original MIT license is in the source headers. SHA256SUMS pins the five downloaded upstream files by content. The local dcf.cpp replaces the temporary v_alpha allocation with a vector so the scratch allocation is released after each key generation. The key-generation and evaluation algorithms are unchanged.

The tables 3 and 4 dealer harness calls keyGenDCF with 64-bit inputs, 64-bit ring outputs, and payload 1. It uses the existing container cryptoTools and seeds the upstream PRNG using the existing libsodium installation. For each logical comparison, the dealer samples a fresh threshold and includes one additive threshold-mask share with each party's key.

The harness packs one threshold-mask share, 65 AES blocks and 65 ring values for each party, for 1,568 bytes per party per comparison. The encoding is specific to the EzPC key. Its matching evaluator is used for the local round-trip test. Historical Kona online results used their original DCF evaluator and key format. Use the two timings with their respective backend labels.
