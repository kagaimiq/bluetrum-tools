
__all__ = [
    'crc_kernel_basis',
    'solve_region_key',
    'recover_region_key'
]

import math
from .cipher import ab_lfsr_cipher
from .crc import ab_crc16

#---------------------------------------
#
# Recovering a region key straight out of an image.
#
# Two properties of the format make this possible without ever touching the chip:
#
#  - The LFSR keystream is GF(2)-linear in the key:  ks(0) == 0  and
#    ks(a ^ b) == ks(a) ^ ks(b).  (It is a Galois LFSR, so every step is linear.)
#  - CRC-16 is affine in its message.
#
# So the per-block check that unpacking already relies on,
#
#     ab_crc16(ciphertext ^ ks(key ^ blockcrc), block+1) == blockcrc
#
# is an *affine* equation in the 32 bits of the key, and can simply be solved.
#
# The catch: each block only pins down 16 bits, and the constraint turns out to
# have a 16-bit kernel that extra blocks do not shrink.  So the solution is a
# coset of 65536 keys which *all* satisfy every block CRC in the image while
# decrypting to completely different data.  Picking the right one needs a look at
# the plaintext itself - see pick_by_entropy() below.
#

def _keystream(key, size):
    """ The raw keystream for a given key """
    return ab_lfsr_cipher(bytes(size), key)


def _crc_linear(data, init):
    """ ab_crc16 with the constant term removed, so that f(a ^ b) == f(a) ^ f(b) """
    return ab_crc16(data, init) ^ ab_crc16(bytes(len(data)), init)


def _block_equation(block, blockcrc, index, blocksize=512):
    """
    Turn one block into 16 linear equations over the key bits.

    Returns (columns, rhs) where columns[i] is the 16-bit image of key bit i,
    and rhs is the 16-bit value the combination has to add up to.
    """
    init = index + 1

    # ks(key ^ blockcrc) == ks(key) ^ ks(blockcrc), again by linearity
    known = bytes(a ^ b for a, b in zip(block, _keystream(blockcrc, blocksize)))

    rhs = (blockcrc
           ^ ab_crc16(bytes(blocksize), init)
           ^ _crc_linear(known, init))

    columns = [_crc_linear(_keystream(1 << i, blocksize), init) for i in range(32)]

    return columns, rhs


def _solve_gf2(rows, rhs, nbits=32):
    """
    Solve a GF(2) system. Returns (particular_solution, kernel_basis), or
    (None, None) when it is inconsistent.
    """
    rows = list(rows)
    rhs = list(rhs)
    pivots = []

    for col in range(nbits):
        p = next((k for k in range(len(pivots), len(rows)) if (rows[k] >> col) & 1), None)
        if p is None:
            continue

        i = len(pivots)
        rows[i], rows[p] = rows[p], rows[i]
        rhs[i], rhs[p] = rhs[p], rhs[i]

        for k in range(len(rows)):
            if k != i and (rows[k] >> col) & 1:
                rows[k] ^= rows[i]
                rhs[k] ^= rhs[i]

        pivots.append(col)

    # any all-zero row with a nonzero rhs means there is no solution at all
    for k in range(len(pivots), len(rows)):
        if rows[k] == 0 and rhs[k]:
            return None, None

    particular = 0
    for i, col in enumerate(pivots):
        if rhs[i]:
            particular |= 1 << col

    # kernel: one basis vector per free column
    free = [c for c in range(nbits) if c not in pivots]
    kernel = []
    for fc in free:
        vec = 1 << fc
        for i, col in enumerate(pivots):
            if (rows[i] >> fc) & 1:
                vec |= 1 << col
        kernel.append(vec)

    return particular, kernel


def crc_kernel_basis(blocksize=512, index=0):
    """ Basis of the key differences that no block CRC can ever detect """
    columns = [_crc_linear(_keystream(1 << i, blocksize), index + 1) for i in range(32)]
    _, kernel = _solve_gf2(columns, [0] * len(columns))
    return kernel or []


def solve_region_key(blocks, blocksize=512):
    """
    Solve for the region key from an iterable of (index, data, blockcrc).

    Returns (particular_key, kernel_basis). Every key in
    particular_key ^ span(kernel_basis) passes all block CRCs.
    """
    rows, rhs = [], []

    for index, data, blockcrc in blocks:
        columns, want = _block_equation(data, blockcrc, index, blocksize)
        for bit in range(16):
            rows.append(sum(((columns[i] >> bit) & 1) << i for i in range(32)))
            rhs.append((want >> bit) & 1)

    return _solve_gf2(rows, rhs)


def _entropy(data):
    counts = [0] * 256
    for b in data:
        counts[b] += 1
    n = len(data)
    return -sum((c / n) * math.log2(c / n) for c in counts if c)


def recover_region_key(blocks, blocksize=512, progress=None):
    """
    Recover the one region key that actually decrypts to something.

    'blocks' is a list of (index, data, blockcrc) tuples - two are enough to
    solve, but the extra ones make the plaintext scoring more reliable.

    Real firmware and resource data has plenty of structure (zero padding,
    repeated bytes), so its Shannon entropy sits far below that of a wrong key's
    output, which looks like noise.  In practice the gap is not subtle: on the
    images this was developed against the correct key scored ~1.3 bits/byte
    against ~7.4 for the runner-up.

    Returns (key, score, runnerup_score), or (None, None, None) on failure.
    """
    particular, kernel = solve_region_key(blocks, blocksize)
    if particular is None:
        return None, None, None

    scored = []
    total = 1 << len(kernel)

    for n in range(total):
        if progress is not None and (n % 4096) == 0:
            progress(n, total)

        delta = 0
        bits = n
        i = 0
        while bits:
            if bits & 1:
                delta ^= kernel[i]
            bits >>= 1
            i += 1

        key = particular ^ delta

        score = 0.0
        for index, data, blockcrc in blocks:
            ks = _keystream(key ^ blockcrc, blocksize)
            plain = bytes(a ^ b for a, b in zip(data, ks))
            score += _entropy(plain)
        scored.append((score / len(blocks), key))

    scored.sort()
    best = scored[0]
    runnerup = scored[1][0] if len(scored) > 1 else None

    return best[1], best[0], runnerup
