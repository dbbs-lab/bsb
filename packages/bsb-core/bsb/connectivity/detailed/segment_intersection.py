import numpy as np
from bsb_native import connect_segments

from ... import config
from ...config import types
from ..strategy import ConnectionStrategy, roi_key
from .shared import Intersectional


@config.node
class SegmentIntersection(Intersectional, ConnectionStrategy):
    """
    Connect cells whose morphology branches, treated as 3D capsules (line
    segments with a radius), come within ``contact_distance`` of each other.

    The whole geometric search runs in the ``bsb-native`` Rust kernel: a
    cell-level BVH (TLAS) over instances does the broad phase, a per-morphology
    segment BVH (BLAS) is built once per unique morphology, and the exact
    segment-to-segment (capsule) distance test is applied to every survivor.
    Python only loads the populations from storage and passes flat arrays; no
    per-pair work happens in Python. The chunk-level region of interest of
    :class:`~bsb.connectivity.detailed.shared.Intersectional` still bounds which
    chunks a job loads.

    Emits the same ``[cell, branch, point]`` location triples as
    :class:`~bsb.connectivity.detailed.voxel_intersection.VoxelIntersection`, so
    the two are interchangeable.

    :param contact_distance: distance, on top of the two segment radii, within
        which two segments form a contact.
    :param favor_cache: build the segment trees on the ``pre`` or ``post`` side;
        favor the side with fewer unique morphologies.
    :param seed: base seed for the ``affinity`` subsampling. It is combined with
        each cell's id, so a run is reproducible regardless of how the network is
        chunked or how the jobs are scheduled. Unused when ``affinity`` is 1.
    :param contacts: distribution of the most synapses a pair of cells may form.
        Drawn once per connected pair and rounded down; that many of the pair's
        contacts are kept, picked at random without replacement, or all of them if
        the pair has fewer. A pair that draws zero or less is not connected. Left
        unset, every contact found is kept.
    """

    contact_distance = config.attr(type=types.float(min=0), default=0.0)
    favor_cache = config.attr(type=types.in_(["pre", "post"]), default="pre")
    seed = config.attr(type=int, required=False)
    contacts = config.attr(type=types.distribution(), required=False)

    def connect(self, pre, post):
        for pre_set in pre.placement:
            for post_set in post.placement:
                self._connect_sets(pre_set, post_set, roi_key(pre), roi_key(post))

    def _connect_sets(self, pre_set, post_set, pre_roi, post_roi):
        pre_ms = self.presynaptic.morpho_loader(pre_set)
        post_ms = self.postsynaptic.morpho_loader(post_set)
        library, pre_idx, post_idx = _build_library(pre_ms, post_ms)
        flat = _flatten_library(library)
        if flat is None:
            return  # no morphology has any segments
        lib_p, lib_q, lib_r, lib_b, lib_pt, lib_off = flat

        pre_pos = np.ascontiguousarray(pre_set.load_positions(), dtype=float)
        post_pos = np.ascontiguousarray(post_set.load_positions(), dtype=float)
        if len(pre_pos) == 0 or len(post_pos) == 0:
            return

        pre_locs, post_locs = connect_segments(
            lib_p,
            lib_q,
            lib_r,
            lib_b,
            lib_pt,
            lib_off,
            pre_idx,
            _rotation_matrices(pre_set),
            pre_pos,
            np.ascontiguousarray(pre_set.load_ids(), dtype=np.int64),
            post_idx,
            _rotation_matrices(post_set),
            post_pos,
            np.ascontiguousarray(post_set.load_ids(), dtype=np.int64),
            self.contact_distance,
            self.favor_cache,
            self.affinity,
            0 if self.seed is None else int(self.seed),
        )
        if len(pre_locs) and self.contacts is not None:
            # Keyed on the strategy, the cell type pair and the chunks involved, so
            # every rank keeps the same contacts for the same chunk pair.
            rng = self.get_rng(
                key=(
                    "connectivity",
                    self.name,
                    "contacts",
                    pre_set.cell_type.name,
                    post_set.cell_type.name,
                    pre_roi,
                    post_roi,
                ),
            )
            pre_locs, post_locs = _cap_contacts(
                pre_locs,
                post_locs,
                pre_set.load_ids(),
                post_set.load_ids(),
                self.contacts,
                rng,
            )
        if len(pre_locs):
            self.connect_cells(pre_set, post_set, pre_locs, post_locs)


def _cap_contacts(pre_locs, post_locs, pre_ids, post_ids, contacts, rng):
    """Keep at most a drawn number of contacts for each connected pair of cells.

    One cap is drawn from `contacts` per pair and rounded down; that many of the
    pair's contacts are kept, picked uniformly without replacement, or all of them
    if the pair has fewer. Pairs whose cap is zero or less are dropped.

    :param pre_locs: ``(K, 3)`` presynaptic ``[cell, branch, point]`` triples.
    :param post_locs: ``(K, 3)`` postsynaptic triples, aligned with `pre_locs`.
    :param pre_ids: global ids of the presynaptic cells, indexed by local index.
    :param post_ids: global ids of the postsynaptic cells, indexed by local index.
    :param contacts: distribution of the cap.
    :type contacts: ~bsb.config._distributions.Distribution
    :param rng: generator to draw the caps and the picks from.
    :returns: the kept ``(pre_locs, post_locs)``.
    """
    pre_gid = np.asarray(pre_ids)[pre_locs[:, 0]]
    post_gid = np.asarray(post_ids)[post_locs[:, 0]]
    # Group the contacts by pair, in an order set by the cells' global ids and the
    # contact locations, so the draws do not depend on the order the kernel
    # emitted them in.
    order = np.lexsort(
        (
            post_locs[:, 2],
            post_locs[:, 1],
            pre_locs[:, 2],
            pre_locs[:, 1],
            post_gid,
            pre_gid,
        )
    )
    pre_locs, post_locs = pre_locs[order], post_locs[order]
    pre_gid, post_gid = pre_gid[order], post_gid[order]
    n = len(order)
    first = np.ones(n, dtype=bool)
    first[1:] = (pre_gid[1:] != pre_gid[:-1]) | (post_gid[1:] != post_gid[:-1])
    starts = np.flatnonzero(first)
    counts = np.diff(np.append(starts, n))
    pair = np.repeat(np.arange(len(starts)), counts)
    caps = np.floor(np.asarray(contacts.draw(len(starts), rng), dtype=float))
    caps = np.clip(caps, 0, counts)
    # Shuffle the contacts within each pair and keep the first `cap` of each.
    shuffled = np.lexsort((rng.random(n), pair))
    rank = np.empty(n, dtype=np.int64)
    rank[shuffled] = np.arange(n) - starts[pair[shuffled]]
    keep = rank < caps[pair]
    return pre_locs[keep], post_locs[keep]


def _build_library(pre_ms, post_ms):
    """Build one shared morphology library across both populations.

    Returns ``(library, pre_idx, post_idx)``: ``library`` is a list of
    per-morphology segment tuples (deduplicated by morphology name), and the two
    index arrays map each cell to its library entry. Equal names are the same
    stored morphology, so they share one library entry and one tree.
    """
    library = []
    name_to_idx: dict = {}

    def index_set(ms):
        remap = []
        for name, morpho in zip(ms.names, ms.iter_morphologies(unique=True), strict=True):
            idx = name_to_idx.get(name)
            if idx is None:
                idx = len(library)
                name_to_idx[name] = idx
                library.append(_morpho_segments(morpho))
            remap.append(idx)
        per_cell = ms.get_indices()
        if len(per_cell) == 0:
            return np.empty(0, dtype=np.int64)
        return np.asarray(remap, dtype=np.int64)[per_cell]

    return library, index_set(pre_ms), index_set(post_ms)


def _flatten_library(library):
    """Concatenate the library into flat per-segment arrays + offsets, or return
    ``None`` if no morphology has any segments."""
    ps, qs, rs, bs, pts, off = [], [], [], [], [], [0]
    for starts, ends, radii, branch, point in library:
        ps.append(starts)
        qs.append(ends)
        rs.append(radii)
        bs.append(branch)
        pts.append(point)
        off.append(off[-1] + len(starts))
    if off[-1] == 0:
        return None
    return (
        np.ascontiguousarray(np.concatenate(ps)),
        np.ascontiguousarray(np.concatenate(qs)),
        np.concatenate(rs),
        np.concatenate(bs),
        np.concatenate(pts),
        np.asarray(off, dtype=np.int64),
    )


def _rotation_matrices(pset):
    """Per-cell ``(N, 3, 3)`` rotation matrices for a placement set."""
    mats = np.array([r.as_matrix() for r in pset.load_rotations().iter()], dtype=float)
    if mats.ndim != 3:
        mats = mats.reshape(-1, 3, 3)
    return np.ascontiguousarray(mats)


def _morpho_segments(morpho):
    """Flatten a morphology into per-segment arrays in its local frame.

    Returns ``(starts, ends, radii, branch, point)``: the ``(M, 3)`` segment
    endpoints, the ``(M,)`` mean segment radius, and the ``(M,)`` branch id and
    in-branch start-point id reported on a contact.
    """
    starts, ends, radii, branch, point = [], [], [], [], []
    for bid, b in enumerate(morpho.branches):
        pts = np.asarray(b.points, dtype=float)
        n = len(pts)
        if n < 2:
            continue
        r = np.asarray(b.radii, dtype=float)
        starts.append(pts[:-1])
        ends.append(pts[1:])
        radii.append((r[:-1] + r[1:]) * 0.5)
        branch.append(np.full(n - 1, bid, dtype=np.int64))
        point.append(np.arange(n - 1, dtype=np.int64))
    if not starts:
        empty3 = np.empty((0, 3), dtype=float)
        empty_i = np.empty(0, dtype=np.int64)
        return empty3, empty3, np.empty(0, dtype=float), empty_i, empty_i
    return (
        np.concatenate(starts),
        np.concatenate(ends),
        np.concatenate(radii),
        np.concatenate(branch),
        np.concatenate(point),
    )


__all__ = ["SegmentIntersection"]
