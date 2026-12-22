import ast
import inspect
import textwrap
import unittest
from collections import defaultdict

import numpy as np
from bsb_test import (
    FixedPosConfigFixture,
    MorphologiesFixture,
    NetworkFixture,
    NumpyTestCase,
    RandomStorageFixture,
    get_test_config,
    skip_parallel,
)

import bsb
from bsb import (
    MPI,
    Branch,
    Configuration,
    ConnectionStrategy,
    ConnectivityError,
    Morphology,
    Scaffold,
    WorkflowError,
)


class TestAllToAll(
    FixedPosConfigFixture,
    RandomStorageFixture,
    NumpyTestCase,
    unittest.TestCase,
    engine_name="hdf5",
):
    def setUp(self):
        super().setUp()
        self.cfg.connectivity.add(
            "all_to_all",
            dict(
                strategy="bsb.connectivity.AllToAll",
                presynaptic=dict(cell_types=["test_cell"]),
                postsynaptic=dict(cell_types=["test_cell"]),
                # These tests expect the full matrix, self connections included.
                allow_autapses=True,
            ),
        )
        self.network = Scaffold(self.cfg, self.storage)
        self.network.compile(clear=True)

    def test_per_block(self):
        # Test that connections can be stored over chunked layout and can be loaded again.
        cs = self.network.get_connectivity_set("all_to_all")
        for _lchunk, g_itr in cs.nested_iter_connections(direction="out"):
            for _gchunk, conns in g_itr:
                ids = conns[0][:, 0]
                self.assertEqual((625,), ids.shape, "625 local_locs per block expected")
                u, c = np.unique(ids, return_counts=True)
                self.assertEqual(25, len(u), "expected exactly 25 local cells")
                self.assertClose(np.arange(0, 25), np.sort(u))
                self.assertClose(25, c)
                ids = conns[1][:, 0]
                self.assertEqual((625,), ids.shape, "625 global_locs per block expected")
                u, c = np.unique(ids, return_counts=True)
                self.assertEqual(25, len(u), "expected exactly 25 global cells")
                self.assertClose(np.arange(0, 25), np.sort(u))
                self.assertClose(25, c)
        self.assertEqual(100 * 100, len(self.network.get_connectivity_set("all_to_all")))

    def test_per_local(self):
        cs = self.network.get_connectivity_set("all_to_all")
        for lchunk in cs.get_local_chunks(direction="out"):
            local_locs, gchunk_ids, global_locs = cs.load_local_connections("out", lchunk)
            ids = local_locs[:, 0]
            self.assertEqual((2500,), ids.shape, "2500 conns per chunk expected")
            u, c = np.unique(ids, return_counts=True)
            self.assertEqual(25, len(u), "expected exactly 25 local cells")
            self.assertClose(np.arange(0, 25), np.sort(u))
            self.assertClose(100, c, "expected 100 global targets per local cell")
            ids = global_locs[:, 0]
            self.assertEqual((2500,), ids.shape, "2500 conns per chunk expected")
            u, c = np.unique(ids, return_counts=True)
            self.assertEqual(25, len(u), "expected exactly 25 global cells")
            self.assertClose(np.arange(0, 25), np.sort(u))
            self.assertClose(100, c, "expected 25 local sources per global cell")
        self.assertEqual(100 * 100, len(self.network.get_connectivity_set("all_to_all")))

    def test_affinity(self):
        # test selection is bernoulli with p=affinity
        affinity = 0.6
        self.cfg.connectivity["all_to_all"] = dict(
            strategy="bsb.connectivity.AllToAll",
            presynaptic=dict(cell_types=["test_cell"]),
            postsynaptic=dict(cell_types=["test_cell"]),
            affinity=affinity,
        )
        self.network = Scaffold(self.cfg, self.storage)
        self.network.compile(redo=True, only=["all_to_all"])
        nb_conn = len(self.network.get_connectivity_set("all_to_all"))
        n = 100 * 100
        # apply central limit theorem to compare to N(0,1). Threshold rejection is 0.001
        self.assertLess(
            np.abs(nb_conn - n * affinity) / (np.sqrt(n * affinity * (1 - affinity))),
            3.27,
            "This test should fail only once in every 1000 trials",
        )


class TestConnectivitySet(
    FixedPosConfigFixture,
    RandomStorageFixture,
    NumpyTestCase,
    unittest.TestCase,
    engine_name="hdf5",
):
    def setUp(self):
        super().setUp()
        self.cfg.connectivity.add(
            "all_to_all",
            dict(
                strategy="bsb.connectivity.AllToAll",
                presynaptic=dict(cell_types=["test_cell"]),
                postsynaptic=dict(cell_types=["test_cell"]),
                # These tests expect the full matrix, self connections included.
                allow_autapses=True,
            ),
        )
        self.network = Scaffold(self.cfg, self.storage)
        self.network.compile(clear=True)

    def test_load_all(self):
        cs = self.network.get_connectivity_set("all_to_all")
        data = cs.load_connections().all()
        try:
            pre, post = data
        except (ValueError, TypeError):
            self.fail("`load_connections` did not return 2 args")
        self.assertEqual(10000, len(pre), "expected full 10k pre locs")
        self.assertEqual(10000, len(post), "expected full 10k post locs")

    def test_load_local(self):
        cs = self.network.get_connectivity_set("all_to_all")
        chunks = cs.get_local_chunks("inc")
        data = cs.load_local_connections("inc", chunks[0])
        try:
            lloc, gcol, gloc = data
        except (ValueError, TypeError):
            self.fail("`load_local_connections` did not return 3 args")
        self.assertEqual(2500, len(lloc), "expected full 10k local locs")
        self.assertEqual(2500, len(gcol), "expected full 10k global chunk ids")
        self.assertEqual(2500, len(gloc), "expected full 10k global locs")
        self.assertEqual(4, len(np.unique(gcol)), "Expected data from 4 global chunks")
        self.assertEqual(25, len(np.unique(lloc, axis=0)), "Expected 25 locals")
        unique_globals = len(np.unique(np.hstack((gcol.reshape(-1, 1), gloc)), axis=0))
        self.assertEqual(100, unique_globals, "Expected 100 globals")

    def test_flat_iter(self):
        cs = self.network.get_connectivity_set("all_to_all")
        itr = cs.flat_iter_connections()
        self.check_a2a_flat_iter(itr, ["inc", "out"], 4, 4)

    def test_nested_iter(self):
        cs = self.network.get_connectivity_set("all_to_all")
        try:
            iter(cs.nested_iter_connections())
        except TypeError:
            self.fail("expected iteratable")
        dirs = iter(["inc", "out"])
        for dir, local_itr in cs.nested_iter_connections():
            self.assertEqual(next(dirs), dir, "expected `inc` then `out` as direction")
            lchunks = []
            for lchunk, global_itr in local_itr:
                lchunks.append(lchunk)
                gchunks = []
                for gchunk, data in global_itr:
                    gchunks.append(gchunk)
                    try:
                        locals_, globals_ = data
                    except TypeError:
                        self.fail(
                            "`nested_iter_connections` return value should be unpackable"
                        )
                    except ValueError:
                        self.fail("`nested_iter_connections` should return 2 data values")
                    self.assertClose(625, len(locals_), "expected 625 local locs")
                    self.assertClose(625, len(globals_), "expected 625 global locs")
                self.assertEqual(4, len(gchunks), "expected 4 global chunks")
                self.assertEqual(
                    len(gchunks),
                    len(np.unique(gchunks, axis=0)),
                    "each local iter should go to each global chunk exactly once",
                )
            self.assertEqual(4, len(lchunks), "expected 4 local chunks")
            self.assertEqual(
                len(lchunks),
                len(np.unique(lchunks, axis=0)),
                "each dir iter should go to each local chunk exactly once",
            )

    def test_incoming(self):
        cs = self.network.get_connectivity_set("all_to_all")
        flat = cs.flat_iter_connections
        self.check_a2a_flat_iter(iter(flat(direction="inc")), ["inc"], 4, 4)

    def test_outgoing(self):
        cs = self.network.get_connectivity_set("all_to_all")
        flat = cs.flat_iter_connections
        self.check_a2a_flat_iter(iter(flat(direction="out")), ["out"], 4, 4)

    def test_from(self):
        cs = self.network.get_connectivity_set("all_to_all")
        flat = cs.flat_iter_connections
        chunks = cs.get_local_chunks("inc")
        self.check_a2a_flat_iter(iter(flat("out", chunks)), ["out"], 4, 4)
        self.check_a2a_flat_iter(iter(flat("out", chunks[0])), ["out"], 1, 4)

    def test_to(self):
        cs = self.network.get_connectivity_set("all_to_all")
        flat = cs.flat_iter_connections
        chunks = cs.get_local_chunks("inc")
        self.check_a2a_flat_iter(iter(flat("out", global_=chunks)), ["out"], 4, 4)
        self.check_a2a_flat_iter(iter(flat("out", global_=chunks[0])), ["out"], 4, 1)

    def test_from_to(self):
        cs = self.network.get_connectivity_set("all_to_all")
        flat = cs.flat_iter_connections
        chunks = cs.get_local_chunks("inc")
        self.check_a2a_flat_iter(iter(flat("out", chunks, chunks)), ["out"], 4, 4)
        self.check_a2a_flat_iter(iter(flat("out", chunks[0], chunks)), ["out"], 1, 4)
        self.check_a2a_flat_iter(iter(flat("out", chunks, chunks[0])), ["out"], 4, 1)
        self.check_a2a_flat_iter(iter(flat("out", chunks[0], chunks[0])), ["out"], 1, 1)

    def check_a2a_flat_iter(self, itr, dirs, lcount, gcount):
        self.assertTrue(hasattr(itr, "__next__"), "expected flat iterator")
        spies = defaultdict(lambda: defaultdict(int))
        spies["blocks"] = 0
        spies["block_data"] = []
        while True:
            try:
                data = next(itr)
            except StopIteration:
                break
            except TypeError:
                self.fail("`flat_iter_connections` should be iterable")
            try:
                dir, lchunk, gchunk, block = data
            except TypeError:
                self.fail("`flat_iter_connections` return value should be unpackable")
            except ValueError:
                self.fail("`flat_iter_connections` should return 4 values")
            spies["blocks"] += 1
            spies["dirs"][dir] += 1
            spies["lchunks"][lchunk] += 1
            spies["gchunks"][gchunk] += 1
            spies["block_data"].append(block)
        dircount = len(dirs)
        perdir = lcount * gcount
        blockcount = dircount * perdir
        self.assertEqual(
            blockcount,
            spies["blocks"],
            f"expected {dircount} dir x {lcount} lchunks x {gcount} blocks",
        )
        self.assertEqual(
            sorted(dirs),
            sorted(list(spies["dirs"].keys())),
            f"expected {', '.join(dirs)} blocks",
        )
        for dir in dirs:
            self.assertEqual(
                perdir, spies["dirs"][dir], f"expected {perdir} {dir} blocks"
            )
        local_counts = dict(spies["lchunks"].items())
        self.assertEqual(
            lcount, len(list(local_counts.keys())), f"expected {lcount} local chunks"
        )
        self.assertClose(
            dircount * gcount,
            list(local_counts.values()),
            "expected each local chunk to occur"
            f" {dircount} x {gcount} times: {local_counts}",
        )
        global_counts = dict(spies["gchunks"].items())
        self.assertEqual(
            gcount, len(list(global_counts.keys())), f"expected {gcount} global chunks"
        )
        self.assertClose(
            dircount * lcount,
            list(global_counts.values()),
            "expected each global chunk to occur"
            f" {dircount} x {lcount} times: {global_counts}",
        )
        self.assertClose(
            2,
            [len(block) for block in spies["block_data"]],
            "expected each block to consist of local and global data",
        )
        self.assertClose(
            625,
            [len(block[0]) for block in spies["block_data"]],
            "expected each block to have 625 local locs",
        )
        self.assertClose(
            625,
            [len(block[1]) for block in spies["block_data"]],
            "expected each block to have 625 global locs",
        )
        return spies


class TestConnWithLabels(
    FixedPosConfigFixture,
    RandomStorageFixture,
    NumpyTestCase,
    unittest.TestCase,
    engine_name="hdf5",
):
    def setUp(self):
        super().setUp()
        self.cfg.connectivity.add(
            "all_to_all",
            dict(
                strategy="bsb.connectivity.AllToAll",
                presynaptic=dict(cell_types=["test_cell"]),
                postsynaptic=dict(cell_types=["test_cell"]),
                # These tests expect the full matrix, self connections included.
                allow_autapses=True,
            ),
        )
        self.network = Scaffold(self.cfg, self.storage)
        self.network.compile(skip_connectivity=True)
        ps = self.network.get_placement_set("test_cell")
        ps.label(["from_X"], [3, 60, 99])
        self.network.get_placement_set("test_cell").label(["from_Y"], [3, 7, 19])
        self.network.get_placement_set("test_cell").label(["from_F"], [7, 19])
        self.network.get_placement_set("test_cell").label(["Z"], [24])

    def test_from_label(self):
        self.network.connectivity.all_to_all.presynaptic.labels = ["from_X"]
        self.network.compile(append=True, skip_placement=True)
        cs = self.network.get_connectivity_set("all_to_all")
        allcon = cs.load_connections().all()[0]
        self.assertEqual(300, len(allcon), "should have 3 x 100 cells with from_X label")

    def test_to_label(self):
        self.network.connectivity.all_to_all.postsynaptic.labels = ["from_X"]
        self.network.compile(append=True, skip_placement=True)
        cs = self.network.get_connectivity_set("all_to_all")
        allcon = cs.load_connections().all()[0]
        self.assertEqual(300, len(allcon), "should have 100 x 3 cells with from_X label")

    def test_dupe_from_labels(self):
        self.network.connectivity.all_to_all.presynaptic.labels = [
            "from_X",
            "from_X",
            "from_Y",
        ]
        self.network.compile(append=True, skip_placement=True)
        cs = self.network.get_connectivity_set("all_to_all")
        allcon = cs.load_connections().all()[0]
        # 5 cells labelled either X or Y
        self.assertEqual(
            500, len(allcon), "should have 5 x 100 cells with from_X or from_Y label"
        )

    def test_dupe_labels(self):
        self.network.connectivity.all_to_all.presynaptic.labels = [
            "from_X",
            "from_X",
            "from_Y",
        ]
        self.network.connectivity.all_to_all.postsynaptic.labels = ["from_X", "from_F"]
        self.network.compile(append=True, skip_placement=True)
        cs = self.network.get_connectivity_set("all_to_all")
        allcon = cs.load_connections().all()[0]
        self.assertEqual(
            (3 + 2) * 5, len(allcon), "should have 3 x 100 cells with from_X label"
        )


class TestConnWithSubCellLabels(
    RandomStorageFixture,
    FixedPosConfigFixture,
    NetworkFixture,
    MorphologiesFixture,
    NumpyTestCase,
    unittest.TestCase,
    engine_name="hdf5",
    morpho_filters=["PurkinjeCell", "StellateCell"],
):
    def _morpho_loader(self, ps):
        self.increment += 1
        return ps.load_morphologies()

    def setUp(self):
        super().setUp()
        self.increment = 0
        self.network.connectivity.add(
            "self_intersect",
            dict(
                strategy="bsb.connectivity.VoxelIntersection",
                presynaptic=dict(cell_types=["test_cell"], morphology_labels=["tag_21"]),
                postsynaptic=dict(
                    cell_types=["test_cell"],
                    morphology_labels=["tag_16", "tag_17", "tag_18"],
                    morpho_loader=self._morpho_loader,
                ),
            ),
        )
        self.network.cell_types.test_cell.spatial.morphologies = [
            {"names": self.network.morphologies.list()}
        ]
        self.network.compile(skip_connectivity=True)

    @skip_parallel
    def test_morphology_labels(self):
        f = self.network.connectivity.self_intersect.connect

        def connect_spy(strat, pre, post):
            pre_set = pre.placement[0]
            post_set = post.placement[0]
            self.assertEqual(
                ["tag_21"],
                pre_set._morphology_labels,
                "expected subcell filters",
            )
            ms = pre_set.load_morphologies()
            m = ms.get(0)
            self.assertEqual(
                len(m),
                len(m.set_label_filter(["tag_21"]).as_filtered()),
                "expected morphology to be filtered already",
            )

            self.assertEqual(
                ["tag_16", "tag_17", "tag_18"],
                post_set._morphology_labels,
                "expected subcell filters",
            )
            ms = post_set.load_morphologies()
            m = ms.get(0)
            self.assertEqual(
                len(m),
                len(m.set_label_filter(["tag_16", "tag_17", "tag_18"]).as_filtered()),
                "expected morphology to be filtered already",
            )
            return f(pre, post)

        conn = self.network.connectivity.self_intersect
        conn.connect = connect_spy.__get__(conn)
        try:
            with self.assertWarns(UserWarning):
                self.network.compile(append=True, skip_placement=True)
        except Exception as e:
            raise
            self.fail(f"Unexpected error: {e}")
        self.assertEqual(
            self.increment,
            len(self.chunks) + 1,
            "expect one call of the loading function per chunk + 1 for processing"
            " the region of interest.",
        )
        cs = self.network.get_connectivity_set("self_intersect")
        sloc, dloc = cs.load_connections().all()
        self.assertAll(sloc > -1, "expected only true conn")
        self.assertAll(dloc > -1, "expected only true conn")
        self.assertLess(100, len(cs), "Expected more connections")
        for _dir, schunk, _gchunk, (sloc, _gloc) in cs.flat_iter_connections("out"):
            ps = self.network.get_placement_set("test_cell", chunks=[schunk])
            mset = ps.load_morphologies()
            mids = mset.get_indices(copy=False)[sloc[:, 0]]
            morphos = [*mset.iter_morphologies(unique=True, hard_cache=True)]
            PC = [i for i, m in enumerate(morphos) if m.meta["name"] == "PurkinjeCell"][0]
            self.assertClose(
                [PC],
                np.unique(mids),
                f"expected only PC, stellate found in {schunk} without tag_21",
            )
        for mid, (b, p) in zip(mids, sloc[:, 1:], strict=False):
            m = morphos[mid]
            labels = m.branches[b].labels
            self.assertEqual(
                labels.index_of(["tag_21"]),
                labels[p],
                "expected points labelled `tag_21` only",
            )


class TestVoxelIntersection(
    RandomStorageFixture,
    NetworkFixture,
    NumpyTestCase,
    unittest.TestCase,
    engine_name="hdf5",
):
    def setUp(self):
        self.cfg = Configuration.default(
            cell_types=dict(
                test_cell_A=dict(
                    spatial=dict(radius=1, density=1, morphologies=[dict(names=["A"])])
                ),
                test_cell_B=dict(
                    spatial=dict(radius=1, density=1, morphologies=[dict(names=["B"])])
                ),
            ),
            placement=dict(
                fixed_pos_A=dict(
                    strategy="bsb.placement.FixedPositions",
                    cell_types=["test_cell_A"],
                    partitions=[],
                    positions=[[0, 0, 0], [0, 0, 100], [50, 0, 0], [0, -100, 0]],
                ),
                fixed_pos_B=dict(
                    strategy="bsb.placement.FixedPositions",
                    cell_types=["test_cell_B"],
                    partitions=[],
                    positions=[[95, 0, 0]],
                ),
            ),
        )
        super().setUp()
        self.network.connectivity.add(
            "intersect",
            dict(
                strategy="bsb.connectivity.VoxelIntersection",
                presynaptic=dict(
                    cell_types=["test_cell_A"],
                ),
                postsynaptic=dict(
                    cell_types=["test_cell_B"],
                ),
            ),
        )
        if MPI.get_rank():
            MPI.barrier()
        else:
            mA = Morphology(
                [
                    Branch(
                        [
                            [0, 0, 0],
                            [0, 25, 25],
                            [25, 0, 0],
                            [50, 0, 0],
                        ],
                        [1] * 4,
                    )
                ]
            )
            mA.label(["tip"], [3])
            self.network.morphologies.save("A", mA)
            mB = Morphology(
                [
                    Branch(
                        [
                            [0, 0, 0],
                            [0, 25, 25],
                            [-25, 0, 0],
                            [-50, 0, 0],
                        ],
                        [1] * 4,
                    )
                ]
            )
            mB.label(["top"], [3])
            self.network.morphologies.save("B", mB)
            mC = Morphology(
                [
                    Branch(
                        (
                            b := [
                                [0, 0, 0],
                                [0, 25, 25],
                                [25, 0, 0],
                                [50, 0, 0],
                                [75, 0, 0],
                                [100, 0, 0],
                                [125, 0, 0],
                                [150, 0, 0],
                                [175, 0, 0],
                                [200, 0, 0],
                            ]
                        ),
                        [1] * len(b),
                    )
                ]
            )
            self.network.morphologies.save("C", mC)
            MPI.barrier()

    def test_single_voxel(self):
        # Tests whether voxel intersection works using a few fixed positions and outcomes.
        self.network.compile()
        cs = self.network.get_connectivity_set("intersect")
        pre_chunks, pre_locs, post_chunks, post_locs = next(
            cs.load_connections().chunk_iter()
        )
        self.assertClose(0, pre_chunks, "expected only conns in base chunk")
        self.assertClose(0, post_chunks, "expected only conns in base chunk")
        self.assertEqual(2, len(pre_locs), "expected 2 connections")
        if not (pre_locs[0].tolist() == [0, 0, 3] and post_locs[0].tolist() == [0, 0, 3]):
            self.fail("expected touching morphologies at their tips in (0,3), (0,3)")
        if not (
            (pre_locs[1].tolist() == [1, 0, 0] and post_locs[1].tolist() == [0, 0, 3])
            or (pre_locs[1].tolist() == [1, 0, 2] and post_locs[1].tolist() == [0, 0, 2])
            or (pre_locs[1].tolist() == [1, 0, 3] and post_locs[1].tolist() == [0, 0, 0])
        ):
            self.fail("expected specific overlap")

    def test_single_voxel_labelled(self):
        # Tests whether a morpho with labels is mapped back to the original points
        self.network.connectivity.intersect.presynaptic.morphology_labels = ["tip"]
        self.network.connectivity.intersect.postsynaptic.morphology_labels = ["top"]
        self.network.compile()
        cs = self.network.get_connectivity_set("intersect")
        pre_chunks, pre_locs, post_chunks, post_locs = next(
            cs.load_connections().chunk_iter()
        )
        self.assertClose(0, pre_chunks, "expected only conns in base chunk")
        self.assertClose(0, post_chunks, "expected only conns in base chunk")
        self.assertEqual(1, len(pre_locs), "expected 1 connection")
        if not (pre_locs[0].tolist() == [0, 0, 3] and post_locs[0].tolist() == [0, 0, 3]):
            self.fail("expected touching morphologies at their tips in (0,3), (0,3)")

    def test_single_voxel_label404(self):
        # Tests whether a morpho without labels is properly excluded
        self.network.cell_types.test_cell_A.spatial.morphologies[0].names.append("C")
        self.network.placement.fixed_pos_A.positions = [[0, 0, 0]] * 2
        self.network.placement.fixed_pos_A.distribute = dict(
            morphologies=dict(strategy="roundrobin")
        )
        self.network.connectivity.intersect.presynaptic.morphology_labels = ["tip"]
        self.network.connectivity.intersect.postsynaptic.morphology_labels = ["top"]
        self.network.compile()
        cs = self.network.get_connectivity_set("intersect")
        pre_chunks, pre_locs, post_chunks, post_locs = next(
            cs.load_connections().chunk_iter()
        )
        self.assertClose(0, pre_chunks, "expected only conns in base chunk")
        self.assertClose(0, post_chunks, "expected only conns in base chunk")
        self.assertEqual(1, len(pre_locs), "expected 1 connection")
        if not (pre_locs[0].tolist() == [0, 0, 3] and post_locs[0].tolist() == [0, 0, 3]):
            self.fail("expected touching morphologies at their tips in (0,3), (0,3)")

    def test_contacts(self):
        mB = Morphology(
            [
                Branch(
                    [
                        [0, 0, 0],
                        [0, 0, 100],
                        [0, 100, 100],
                        [0, 100, 0],
                        [0, 0, 0],
                        [100, 0, 0],
                        [200, 0, 0],
                    ],
                    [1] * 7,
                )
            ]
        )
        self.network.morphologies.save("B", mB, overwrite=True)
        self.network.connectivity.intersect.contacts = 1
        self.network.placement.fixed_pos_A.positions = [[0, 0, 0]]
        self.network.placement.fixed_pos_B.positions = [[0, 0, 0]]
        self.network.cell_types.test_cell_A.spatial.morphologies[0].names = ["C"]
        self.network.compile()
        conns = len(self.network.get_connectivity_set("intersect"))
        self.assertGreater(conns, 0, "no connections formed")
        self.network.connectivity.intersect.contacts = 2
        self.network.compile(redo=True)
        new_conns = len(self.network.get_connectivity_set("intersect"))
        self.assertEqual(conns * 2, new_conns, "Expected double contacts")

    def test_autapses(self):
        # Every A cell overlaps with itself, and the cells at [0, 0, 0] and [50, 0, 0]
        # also overlap with each other.
        self.network.connectivity.add(
            "self_intersect",
            dict(
                strategy="bsb.connectivity.VoxelIntersection",
                presynaptic=dict(cell_types=["test_cell_A"]),
                postsynaptic=dict(cell_types=["test_cell_A"]),
            ),
        )
        self.assertFalse(
            self.network.connectivity.self_intersect.allow_autapses,
            "autapses should be excluded by default",
        )
        self.network.compile()
        pre_locs, post_locs = (
            self.network.get_connectivity_set("self_intersect").load_connections().all()
        )
        self.assertGreater(len(pre_locs), 0, "expected connections between cells")
        self.assertAll(pre_locs[:, 0] != post_locs[:, 0], "expected no autapses")

        self.network.connectivity.self_intersect.allow_autapses = True
        self.network.compile(redo=True, only=["self_intersect"])
        pre_locs, post_locs = (
            self.network.get_connectivity_set("self_intersect").load_connections().all()
        )
        autapses = pre_locs[:, 0] == post_locs[:, 0]
        self.assertEqual(
            list(range(4)),
            np.unique(pre_locs[autapses, 0]).tolist(),
            "expected every cell to connect to itself",
        )
        self.assertGreater(np.sum(~autapses), 0, "expected connections between cells")

    def test_zero_contacts(self):
        self.network.connectivity.intersect.contacts = 0
        self.network.placement.fixed_pos_B.positions = [[100, 0, 0]]
        self.network.cell_types.test_cell_A.spatial.morphologies[0].names = ["C"]
        self.network.compile()
        conns = len(self.network.get_connectivity_set("intersect"))
        self.assertEqual(0, conns, "expected no contacts")
        self.network.connectivity.intersect.contacts = -3
        self.network.compile(redo=True)
        conns = len(self.network.get_connectivity_set("intersect"))
        self.assertEqual(0, conns, "expected no contacts")


class TestAutapses(
    RandomStorageFixture, NetworkFixture, unittest.TestCase, engine_name="hdf5"
):
    """
    Connection strategies that connect a cell type to itself keep self connections,
    unless `allow_autapses` is set to false. The cells are spread over several chunks,
    so that the pre- and postsynaptic placement sets do not share their local indices.
    """

    def setUp(self):
        self.cfg = Configuration.default(
            network=dict(x=100, y=100, z=100, chunk_size=[50, 50, 50]),
            partitions=dict(all=dict(type="layer", thickness=100)),
            cell_types=dict(
                cell_A=dict(spatial=dict(radius=1, count=40)),
                cell_B=dict(spatial=dict(radius=1, count=40)),
            ),
            placement=dict(
                random=dict(
                    strategy="bsb.placement.RandomPlacement",
                    cell_types=["cell_A", "cell_B"],
                    partitions=["all"],
                )
            ),
        )
        super().setUp()

    def _compile(self, **strategy):
        self.network.connectivity.add("conn", strategy)
        self.network.compile(clear=True)
        return {
            name: self.network.get_connectivity_set(name).load_connections().all()
            for name in self.network.connectivity.conn.get_output_names()
        }

    def _assert_autapses(self, conns, expect, msg):
        pre_locs, post_locs = conns
        has_autapses = bool(np.any(pre_locs[:, 0] == post_locs[:, 0]))
        self.assertEqual(expect, has_autapses, msg)

    def test_all_to_all(self):
        conns = self._compile(
            strategy="bsb.connectivity.AllToAll",
            presynaptic=dict(cell_types=["cell_A"]),
            postsynaptic=dict(cell_types=["cell_A"]),
            allow_autapses=False,
        )["conn"]
        self._assert_autapses(conns, False, "expected no autapses when disallowed")
        self.assertEqual(40 * 39, len(conns[0]), "expected all pairs but autapses")

    def test_all_to_all_allowed(self):
        conns = self._compile(
            strategy="bsb.connectivity.AllToAll",
            presynaptic=dict(cell_types=["cell_A"]),
            postsynaptic=dict(cell_types=["cell_A"]),
        )["conn"]
        self._assert_autapses(conns, True, "expected autapses by default")
        self.assertEqual(40 * 40, len(conns[0]), "expected all pairs")

    def test_different_types(self):
        # Cells of different types share their ids, they are not autapses.
        conns = self._compile(
            strategy="bsb.connectivity.AllToAll",
            presynaptic=dict(cell_types=["cell_A"]),
            postsynaptic=dict(cell_types=["cell_B"]),
            allow_autapses=False,
        )["conn"]
        self.assertEqual(40 * 40, len(conns[0]), "expected all pairs")

    def _check_degree(self, strategy, degree_key, axis, allow):
        # Connect from and to both types, so that each cell draws from a population
        # that contains itself.
        degree = 79 if not allow else 80
        conns = self._compile(
            strategy=strategy,
            presynaptic=dict(cell_types=["cell_A", "cell_B"]),
            postsynaptic=dict(cell_types=["cell_A", "cell_B"]),
            allow_autapses=allow,
            **{degree_key: degree},
        )
        degrees = {"cell_A": np.zeros(40, dtype=int), "cell_B": np.zeros(40, dtype=int)}
        for tag, locs in conns.items():
            pre_type, post_type = tag.removeprefix("conn_").split("_to_")
            fixed_type = post_type if axis else pre_type
            if pre_type == post_type:
                self._assert_autapses(locs, allow, f"unexpected autapses state in {tag}")
            ids, counts = np.unique(locs[axis][:, 0], return_counts=True)
            degrees[fixed_type][ids] += counts
        for name, d in degrees.items():
            self.assertTrue(np.all(d == degree), f"{name} cells degree is not {degree}")

    def test_fixed_indegree(self):
        # Every cell draws from all 80 cells but itself: an indegree of 79 is exact.
        self._check_degree("bsb.connectivity.FixedIndegree", "indegree", 1, False)

    def test_fixed_indegree_allowed(self):
        self._check_degree("bsb.connectivity.FixedIndegree", "indegree", 1, True)

    def test_fixed_outdegree(self):
        self._check_degree("bsb.connectivity.FixedOutdegree", "outdegree", 0, False)

    def test_fixed_outdegree_allowed(self):
        self._check_degree("bsb.connectivity.FixedOutdegree", "outdegree", 0, True)

    def test_fixed_degree_too_high(self):
        # 80 cells, but only 79 others to connect to.
        with self.assertRaises(WorkflowError):
            self._compile(
                strategy="bsb.connectivity.FixedIndegree",
                presynaptic=dict(cell_types=["cell_A", "cell_B"]),
                postsynaptic=dict(cell_types=["cell_A", "cell_B"]),
                indegree=80,
                allow_autapses=False,
            )

    def test_autapses_allowed_by_default(self):
        from bsb.connectivity import AllToAll, CsvImportConnectivity

        for cls in (AllToAll, CsvImportConnectivity):
            with self.subTest(strategy=cls.__name__):
                self.assertTrue(cls.allow_autapses.default, "autapses should be kept")

    def test_geometric_autapses_excluded_by_default(self):
        from bsb.connectivity import (
            MorphologyToShapeIntersection,
            SegmentIntersection,
            ShapeToMorphologyIntersection,
            ShapeToShapeIntersection,
            VoxelIntersection,
        )

        for cls in (
            VoxelIntersection,
            SegmentIntersection,
            MorphologyToShapeIntersection,
            ShapeToMorphologyIntersection,
            ShapeToShapeIntersection,
        ):
            with self.subTest(strategy=cls.__name__):
                self.assertFalse(cls.allow_autapses.default, "autapses should be removed")


class TestFixedIndegree(
    RandomStorageFixture, NetworkFixture, unittest.TestCase, engine_name="hdf5"
):
    def setUp(self) -> None:
        self.cfg = get_test_config("indegree")
        super().setUp()

    def test_indegree(self):
        self.network.compile()
        cs = self.network.get_connectivity_set("indegree")
        _, post_locs = cs.load_connections().all()
        ps = self.network.get_placement_set("inhibitory")
        u, c = np.unique(post_locs[:, 0], return_counts=True)
        self.assertTrue(
            np.array_equal(np.arange(len(ps)), np.sort(u)),
            "Not all post cells have connections",
        )
        self.assertTrue(np.all(c == 50), "Not all cells have indegree 50")

    def test_multi_indegree(self):
        self.network.compile()
        for post_name in ("inhibitory", "extra"):
            post_ps = self.network.get_placement_set(post_name)
            total = np.zeros(len(post_ps), dtype=int)
            for pre_name in ("excitatory", "extra"):
                cs = self.network.get_connectivity_set(
                    f"multi_indegree_{pre_name}_to_{post_name}"
                )
                _, post_locs = cs.load_connections().all()
                _ps = self.network.get_placement_set("inhibitory")
                u, c = np.unique(post_locs[:, 0], return_counts=True)
                this = np.zeros(len(post_ps), dtype=int)
                this[u] = c
                total += this
            self.assertTrue(np.all(total == 50), "Not all cells have indegree 50")


class TestFixedOutdegree(
    RandomStorageFixture, NetworkFixture, unittest.TestCase, engine_name="hdf5"
):
    def setUp(self) -> None:
        self.cfg = get_test_config("outdegree")
        super().setUp()

    def test_outdegree(self):
        self.network.compile()
        cs = self.network.get_connectivity_set("outdegree")
        pre_locs, _ = cs.load_connections().all()
        ps = self.network.get_placement_set("excitatory")
        u, c = np.unique(pre_locs[:, 0], return_counts=True)
        self.assertTrue(
            np.array_equal(np.arange(len(ps)), np.sort(u)),
            "Not all post cells have connections",
        )
        self.assertTrue(np.all(c == 50), "Not all cells have outdegree 50")

    def test_multi_outdegree(self):
        self.network.compile()
        for pre_name in ("excitatory", "extra"):
            post_ps = self.network.get_placement_set(pre_name)
            total = np.zeros(len(post_ps), dtype=int)
            for post_name in ("inhibitory", "extra"):
                cs = self.network.get_connectivity_set(
                    f"multi_outdegree_{pre_name}_to_{post_name}"
                )
                pre_locs, _ = cs.load_connections().all()
                _ps = self.network.get_placement_set("inhibitory")
                u, c = np.unique(pre_locs[:, 0], return_counts=True)
                this = np.zeros(len(post_ps), dtype=int)
                this[u] = c
                total += this
            self.assertTrue(np.all(total == 50), "Not all cells have outdegree 50")


class TestOutputNamingSingle(unittest.TestCase):
    """Test output naming as specified in: https://github.com/dbbs-lab/bsb-core/issues/823"""

    def setUp(self):
        super().setUp()
        self.cfg = Configuration.default(
            connectivity=dict(
                x=dict(
                    strategy="bsb.connectivity.VoxelIntersection",
                    presynaptic=dict(cell_types=["A"]),
                    postsynaptic=dict(cell_types=["B"]),
                )
            ),
            cell_types=dict(
                A=dict(spatial=dict(radius=1, count=1)),
                B=dict(spatial=dict(radius=1, count=1)),
                C=dict(spatial=dict(radius=1, count=1)),
            ),
        )

    def test_output_naming_args(self):
        with self.assertRaises(RuntimeError):
            self.cfg.connectivity.x.get_output_names(pre=self.cfg.cell_types.A)
        with self.assertRaises(RuntimeError):
            self.cfg.connectivity.x.get_output_names(post=self.cfg.cell_types.B)
        self.cfg.connectivity.x.get_output_names(
            pre=self.cfg.cell_types.A, post=self.cfg.cell_types.B
        )
        self.cfg.connectivity.x.get_output_names()

    def test_output_naming(self):
        self.cfg.connectivity.x.output_naming = "wow"
        self.assertEqual(["wow"], self.cfg.connectivity.x.get_output_names())
        self.assertEqual(
            ["wow"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.B
            ),
        )

    def test_naming_convention(self):
        self.assertEqual(["x"], self.cfg.connectivity.x.get_output_names())
        self.assertEqual(
            ["x"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.B
            ),
        )

    def test_output_naming_list(self):
        self.cfg.connectivity.x.output_naming = ["wow:type_1", "wow:type_2"]
        self.assertEqual(
            ["wow:type_1", "wow:type_2"], self.cfg.connectivity.x.get_output_names()
        )
        self.assertEqual(
            ["wow:type_1", "wow:type_2"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.B
            ),
        )

    def test_output_naming_dict(self):
        """
        Test that we can specify cell pair outputs.
        """
        self.cfg.connectivity.x.output_naming = {"A": {"B": "zzz"}}
        self.assertEqual(["zzz"], self.cfg.connectivity.x.get_output_names())
        self.assertEqual(
            ["zzz"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.B
            ),
        )

    def test_output_naming_dict_list(self):
        """
        Test that we can specify cell pair outputs.
        """
        self.cfg.connectivity.x.output_naming = {"A": {"B": ["zzz", "bb"]}}
        self.assertEqual(["zzz", "bb"], self.cfg.connectivity.x.get_output_names())
        self.assertEqual(
            ["zzz", "bb"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.B
            ),
        )

    def test_output_naming_dict_blocked(self):
        """
        Test that we skip nulled output names.
        """
        self.cfg.connectivity.x.output_naming = {"A": {"B": None}}
        self.assertEqual([], self.cfg.connectivity.x.get_output_names())
        self.assertEqual(
            [],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.B
            ),
        )

    def test_output_naming_dict_missing(self):
        """
        Test that we infer missing output names according to naming convention.
        """
        self.cfg.connectivity.x.output_naming = {}
        self.assertEqual(["x"], self.cfg.connectivity.x.get_output_names())
        self.assertEqual(
            ["x"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.B
            ),
        )

    def test_output_naming_flipped_input(self):
        with self.assertRaises(ValueError):
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.B, self.cfg.cell_types.A
            )

    def test_output_naming_invalid_input(self):
        with self.assertRaises(ValueError):
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.C
            )


class TestOutputNamingMultiConvention(unittest.TestCase):
    """Test output naming as specified in: https://github.com/dbbs-lab/bsb-core/issues/823"""

    def setUp(self):
        super().setUp()
        self.cfg = Configuration.default(
            connectivity=dict(
                x=dict(
                    strategy="bsb.connectivity.VoxelIntersection",
                    presynaptic=dict(cell_types=["A", "B"]),
                    postsynaptic=dict(cell_types=["C", "D", "E"]),
                )
            ),
            cell_types=dict(
                A=dict(spatial=dict(radius=1, count=1)),
                B=dict(spatial=dict(radius=1, count=1)),
                C=dict(spatial=dict(radius=1, count=1)),
                D=dict(spatial=dict(radius=1, count=1)),
                E=dict(spatial=dict(radius=1, count=1)),
            ),
        )

    def test_output_naming_multi(self):
        self.assertEqual(
            ["x_A_to_C", "x_A_to_D", "x_A_to_E", "x_B_to_C", "x_B_to_D", "x_B_to_E"],
            self.cfg.connectivity.x.get_output_names(),
        )

    def test_output_naming_multi_list(self):
        self.cfg.connectivity.x.output_naming = ["base1", "base2"]
        self.assertEqual(
            [
                "base1_A_to_C",
                "base1_A_to_D",
                "base1_A_to_E",
                "base1_B_to_C",
                "base1_B_to_D",
                "base1_B_to_E",
                "base2_A_to_C",
                "base2_A_to_D",
                "base2_A_to_E",
                "base2_B_to_C",
                "base2_B_to_D",
                "base2_B_to_E",
            ],
            self.cfg.connectivity.x.get_output_names(),
        )


class TestOutputNamingMultiExpl(unittest.TestCase):
    """Test output naming as specified in: https://github.com/dbbs-lab/bsb-core/issues/823"""

    def setUp(self):
        super().setUp()
        self.cfg = Configuration.default(
            connectivity=dict(
                x=dict(
                    strategy="bsb.connectivity.VoxelIntersection",
                    presynaptic=dict(cell_types=["A", "B"]),
                    postsynaptic=dict(cell_types=["C", "D", "E"]),
                    output_naming=dict(
                        A=dict(C="x_A_to_C", D="A_to_D"),
                        B=dict(C=["B_to_C:type_1", "B_to_C:type_2", "anomalies"], D=None),
                    ),
                )
            ),
            cell_types=dict(
                A=dict(spatial=dict(radius=1, count=1)),
                B=dict(spatial=dict(radius=1, count=1)),
                C=dict(spatial=dict(radius=1, count=1)),
                D=dict(spatial=dict(radius=1, count=1)),
                E=dict(spatial=dict(radius=1, count=1)),
            ),
        )

    def test_output_naming_flipped_input(self):
        with self.assertRaises(ValueError):
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.C, self.cfg.cell_types.A
            )

    def test_output_naming_invalid_input(self):
        with self.assertRaises(ValueError):
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.B
            )

    def test_output_naming_explicit(self):
        self.assertEqual(
            ["x_A_to_C"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.C
            ),
        )
        self.assertEqual(
            ["A_to_D"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.D
            ),
        )

    def test_output_naming_inferred(self):
        self.assertEqual(
            ["x_A_to_E"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.A, self.cfg.cell_types.E
            ),
        )
        self.assertEqual(
            ["x_B_to_E"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.B, self.cfg.cell_types.E
            ),
        )

    def test_output_naming_list(self):
        self.assertEqual(
            ["B_to_C:type_1", "B_to_C:type_2", "anomalies"],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.B, self.cfg.cell_types.C
            ),
        )

    def test_output_naming_blocked(self):
        self.assertEqual(
            [],
            self.cfg.connectivity.x.get_output_names(
                self.cfg.cell_types.B, self.cfg.cell_types.D
            ),
        )

    def test_output_naming(self):
        self.assertEqual(
            [
                "x_A_to_C",
                "A_to_D",
                "x_A_to_E",
                "B_to_C:type_1",
                "B_to_C:type_2",
                "anomalies",
                "x_B_to_E",
            ],
            self.cfg.connectivity.x.get_output_names(),
        )


class TestOutputNamingConnect(
    RandomStorageFixture, NetworkFixture, unittest.TestCase, engine_name="hdf5"
):
    """
    Test that connectivity sets can only be formed according to output naming
     as specified in: https://github.com/dbbs-lab/bsb-core/issues/823
    """

    def setUp(self):
        class Strat(ConnectionStrategy):
            def connect(self, pre, post):
                pass

        self.cfg = Configuration.default(
            connectivity=dict(
                x=dict(
                    strategy=Strat,
                    presynaptic=dict(cell_types=["A", "B"]),
                    postsynaptic=dict(cell_types=["C", "D", "E"]),
                    output_naming=dict(
                        A=dict(C="x_A_to_C", D="A_to_D"),
                        B=dict(C=["B_to_C:type_1", "B_to_C:type_2", "anomalies"], D=None),
                    ),
                )
            ),
            cell_types=dict(
                A=dict(spatial=dict(radius=1, count=1)),
                B=dict(spatial=dict(radius=1, count=1)),
                C=dict(spatial=dict(radius=1, count=1)),
                D=dict(spatial=dict(radius=1, count=1)),
                E=dict(spatial=dict(radius=1, count=1)),
            ),
        )
        super().setUp()

    def test_connect_cells_no_tag(self):
        ps_pre = self.network.get_placement_set("A")
        ps_post = self.network.get_placement_set("C")
        self.network.connectivity.x.connect_cells(ps_pre, ps_post, [], [])
        self.assertTrue(
            self.network.storage._ConnectivitySet.exists(
                self.network.storage._engine, "x_A_to_C"
            )
        )

    def test_connect_cells_wrong_tag(self):
        ps_pre = self.network.get_placement_set("A")
        ps_post = self.network.get_placement_set("C")
        with self.assertRaises(ConnectivityError):
            self.network.connectivity.x.connect_cells(
                ps_pre, ps_post, [], [], tag="wrong"
            )

    def test_connect_cells_missing_tag(self):
        ps_pre = self.network.get_placement_set("B")
        ps_post = self.network.get_placement_set("C")
        with self.assertRaises(ConnectivityError):
            self.network.connectivity.x.connect_cells(ps_pre, ps_post, [], [])

    def test_connect_cells_specified_tag(self):
        ps_pre = self.network.get_placement_set("B")
        ps_post = self.network.get_placement_set("C")
        self.network.connectivity.x.connect_cells(
            ps_pre, ps_post, [], [], tag="B_to_C:type_2"
        )
        self.assertTrue(
            self.network.storage._ConnectivitySet.exists(
                self.network.storage._engine, "B_to_C:type_2"
            )
        )

    def test_connect_cells_blocked(self):
        ps_pre = self.network.get_placement_set("B")
        ps_post = self.network.get_placement_set("D")
        with self.assertRaises(ConnectivityError):
            self.network.connectivity.x.connect_cells(ps_pre, ps_post, [], [])


class TestSegmentIntersection(
    RandomStorageFixture,
    NetworkFixture,
    NumpyTestCase,
    unittest.TestCase,
    engine_name="hdf5",
):
    """End-to-end check that the bsb-native segment-intersection kernel connects
    cells whose morphologies overlap, and leaves distant cells unconnected."""

    def setUp(self):
        self.cfg = Configuration.default(
            cell_types=dict(
                test_cell_A=dict(
                    spatial=dict(radius=1, density=1, morphologies=[dict(names=["A"])])
                ),
                test_cell_B=dict(
                    spatial=dict(radius=1, density=1, morphologies=[dict(names=["B"])])
                ),
            ),
            placement=dict(
                fixed_A=dict(
                    strategy="bsb.placement.FixedPositions",
                    cell_types=["test_cell_A"],
                    partitions=[],
                    # cell 1 ([50,0,0]) overlaps B; cell 2 ([0,0,300]) is far away.
                    positions=[[0, 0, 0], [50, 0, 0], [0, 0, 300]],
                ),
                fixed_B=dict(
                    strategy="bsb.placement.FixedPositions",
                    cell_types=["test_cell_B"],
                    partitions=[],
                    positions=[[95, 0, 0]],
                ),
            ),
        )
        super().setUp()
        self.network.connectivity.add(
            "intersect",
            dict(
                strategy="bsb.connectivity.SegmentIntersection",
                presynaptic=dict(cell_types=["test_cell_A"]),
                postsynaptic=dict(cell_types=["test_cell_B"]),
                contact_distance=10.0,
            ),
        )
        if MPI.get_rank():
            MPI.barrier()
        else:
            mA = Morphology(
                [Branch([[0, 0, 0], [0, 25, 25], [25, 0, 0], [50, 0, 0]], [1] * 4)]
            )
            self.network.morphologies.save("A", mA)
            mB = Morphology(
                [Branch([[0, 0, 0], [0, 25, 25], [-25, 0, 0], [-50, 0, 0]], [1] * 4)]
            )
            self.network.morphologies.save("B", mB)
            MPI.barrier()

    def test_segment_contacts(self):
        self.network.compile()
        cs = self.network.get_connectivity_set("intersect")
        total = 0
        for (
            _pre_chunks,
            pre_locs,
            _post_chunks,
            _post_locs,
        ) in cs.load_connections().chunk_iter():
            total += len(pre_locs)
        self.assertGreater(
            total, 0, "expected the overlapping A/B morphologies to connect"
        )

    def test_autapses(self):
        # Every A cell intersects with itself, and the cells at [0, 0, 0] and
        # [50, 0, 0] also intersect with each other.
        self.network.connectivity.add(
            "self_intersect",
            dict(
                strategy="bsb.connectivity.SegmentIntersection",
                presynaptic=dict(cell_types=["test_cell_A"]),
                postsynaptic=dict(cell_types=["test_cell_A"]),
                contact_distance=10.0,
            ),
        )
        self.assertFalse(
            self.network.connectivity.self_intersect.allow_autapses,
            "autapses should be excluded by default",
        )
        self.network.compile()
        pre_locs, post_locs = (
            self.network.get_connectivity_set("self_intersect").load_connections().all()
        )
        self.assertGreater(len(pre_locs), 0, "expected connections between cells")
        self.assertAll(pre_locs[:, 0] != post_locs[:, 0], "expected no autapses")

        self.network.connectivity.self_intersect.allow_autapses = True
        self.network.compile(redo=True, only=["self_intersect"])
        pre_locs, post_locs = (
            self.network.get_connectivity_set("self_intersect").load_connections().all()
        )
        autapses = pre_locs[:, 0] == post_locs[:, 0]
        self.assertEqual(
            list(range(3)),
            np.unique(pre_locs[autapses, 0]).tolist(),
            "expected every cell to connect to itself",
        )

    def _pair_counts(self, name):
        pre_locs, post_locs = (
            self.network.get_connectivity_set(name).load_connections().all()
        )
        pairs, counts = np.unique(
            np.column_stack((pre_locs[:, 0], post_locs[:, 0])), axis=0, return_counts=True
        )
        return dict(zip(map(tuple, pairs), counts, strict=True)), pre_locs, post_locs

    def _add_capped(self, name, contacts):
        self.network.connectivity.add(
            name,
            dict(
                strategy="bsb.connectivity.SegmentIntersection",
                presynaptic=dict(cell_types=["test_cell_A"]),
                postsynaptic=dict(cell_types=["test_cell_B"]),
                contact_distance=10.0,
                contacts=contacts,
            ),
        )

    def test_contacts_cap(self):
        self._add_capped("capped", 2)
        self.network.compile()
        uncapped, all_pre, all_post = self._pair_counts("intersect")
        capped, pre_locs, post_locs = self._pair_counts("capped")
        self.assertGreater(max(uncapped.values()), 2, "fixture must exceed the cap")
        self.assertEqual(
            {pair: min(2, n) for pair, n in uncapped.items()},
            capped,
            "every pair should keep min(cap, found) contacts",
        )
        found = set(map(tuple, np.column_stack((all_pre, all_post))))
        kept = [tuple(row) for row in np.column_stack((pre_locs, post_locs))]
        self.assertEqual(
            len(kept), len(set(kept)), "contacts are drawn without replacement"
        )
        self.assertTrue(set(kept) <= found, "kept contacts must be found contacts")

    def test_contacts_zero(self):
        self._add_capped("none", 0)
        self.network.compile()
        # No pair is kept, so no connections are stored and no set is created.
        self.assertNotIn("none", [cs.tag for cs in self.network.get_connectivity_sets()])
        self.assertIn(
            "intersect", [cs.tag for cs in self.network.get_connectivity_sets()]
        )


class _FakeDistribution:
    """Stands in for a `Distribution`, returning fixed caps in pair order."""

    def __init__(self, caps):
        self.caps = np.asarray(caps, dtype=float)

    def draw(self, n, rng=None):
        assert n == len(self.caps), "one cap must be drawn per pair"
        return self.caps


class TestCapContacts(NumpyTestCase, unittest.TestCase):
    """Unit checks of the per pair contact selection of `SegmentIntersection`."""

    def setUp(self):
        # Three pairs, by global id: (10, 20) with 4 contacts, (10, 21) with 1
        # contact and (11, 20) with 3 contacts. Local index i maps to id 10 + i on
        # the pre side and 20 + i on the post side.
        self.pre = np.array(
            [[0, 0, i] for i in range(4)] + [[0, 1, 0]] + [[1, 2, i] for i in range(3)]
        )
        self.post = np.array(
            [[0, 5, i] for i in range(4)] + [[1, 6, 0]] + [[0, 7, i] for i in range(3)]
        )
        self.pre_ids = np.array([10, 11])
        self.post_ids = np.array([20, 21])

    def _cap(self, caps, pre=None, post=None, seed=0):
        from bsb.connectivity.detailed.segment_intersection import _cap_contacts

        return _cap_contacts(
            self.pre if pre is None else pre,
            self.post if post is None else post,
            self.pre_ids,
            self.post_ids,
            _FakeDistribution(caps),
            np.random.default_rng(seed),
        )

    def _counts(self, pre, post):
        pairs = [
            (self.pre_ids[a], self.post_ids[b])
            for a, b in zip(pre[:, 0], post[:, 0], strict=True)
        ]
        return {p: pairs.count(p) for p in set(pairs)}

    def test_caps_each_pair(self):
        pre, post = self._cap([2, 5, 3])
        self.assertEqual({(10, 20): 2, (10, 21): 1, (11, 20): 3}, self._counts(pre, post))

    def test_rounds_down_and_drops_non_positive(self):
        pre, post = self._cap([1.9, 0.5, -2])
        self.assertEqual({(10, 20): 1}, self._counts(pre, post))

    def test_without_replacement(self):
        for seed in range(20):
            pre, post = self._cap([3, 1, 3], seed=seed)
            rows = [tuple(r) for r in np.column_stack((pre, post))]
            self.assertEqual(len(rows), len(set(rows)), "a contact was picked twice")

    def test_picks_vary(self):
        picks = {tuple(self._cap([1, 1, 1], seed=seed)[0][:, 2]) for seed in range(20)}
        self.assertGreater(len(picks), 1, "the kept contacts should be random")

    def test_independent_of_kernel_order(self):
        perm = np.random.default_rng(7).permutation(len(self.pre))
        a = self._cap([2, 1, 2], seed=3)
        b = self._cap([2, 1, 2], pre=self.pre[perm], post=self.post[perm], seed=3)
        self.assertClose(a[0], b[0])
        self.assertClose(a[1], b[1])

    def test_empty(self):
        pre, post = self._cap([], pre=np.empty((0, 3), int), post=np.empty((0, 3), int))
        self.assertEqual(0, len(pre))


class TestPublicConnectionStrategies(unittest.TestCase):
    """
    Every :class:`~bsb.connectivity.strategy.ConnectionStrategy` reachable from the
    public ``bsb`` API must be runnable. The job pool invokes ``strategy.connect(pre,
    post)``, so a public strategy whose ``connect`` cannot bind that call, or whose body
    is a placeholder, can only fail at compile time, after the user has configured it.
    """

    def _public_strategies(self):
        for name in sorted(bsb.__annotations__):
            obj = getattr(bsb, name)
            if (
                isinstance(obj, type)
                and issubclass(obj, ConnectionStrategy)
                and not inspect.isabstract(obj)
            ):
                yield name, obj

    def test_public_strategies_found(self):
        # Guards the guard: an empty iteration makes the tests below vacuous.
        self.assertNotEqual([], [name for name, _ in self._public_strategies()])

    def test_connect_is_callable_by_the_job_pool(self):
        for name, strategy in self._public_strategies():
            with self.subTest(strategy=name):
                signature = inspect.signature(strategy.connect)
                try:
                    signature.bind(None, "pre", "post")
                except TypeError:
                    self.fail(
                        f"public strategy '{name}' has connect{signature}, which the "
                        f"job pool's `connect(pre, post)` call cannot bind"
                    )

    def test_connect_is_not_a_placeholder(self):
        for name, strategy in self._public_strategies():
            with self.subTest(strategy=name):
                source = textwrap.dedent(inspect.getsource(strategy.connect))
                body = ast.parse(source).body[0].body
                if isinstance(body[0], ast.Expr) and isinstance(
                    body[0].value, ast.Constant
                ):
                    body = body[1:]  # Drop the docstring.
                is_stub = (
                    len(body) == 1
                    and isinstance(body[0], ast.Raise)
                    and "NotImplementedError" in ast.dump(body[0])
                )
                self.assertFalse(
                    is_stub,
                    f"public strategy '{name}' only raises NotImplementedError; "
                    f"strategies that cannot run should not be public API",
                )


class TestConnectivityReproducibility(
    RandomStorageFixture, NumpyTestCase, unittest.TestCase, engine_name="hdf5"
):
    """
    Connectivity draws have to come from the configured randomness, or a seed cannot
    reproduce a connectome and two ranks can disagree about the same chunk pair.

    Positions are fixed so that only the connectivity draw varies: placement has its
    own randomness, and letting it move would test that instead of this.
    """

    def _cfg(self, seed):
        cfg = Configuration.default(
            network=dict(x=100, y=100, z=100, chunk_size=[100, 100, 100]),
            cell_types=dict(
                pre=dict(spatial=dict(radius=2, count=40)),
                post=dict(spatial=dict(radius=2, count=40)),
            ),
            placement=dict(
                fixed=dict(
                    strategy="bsb.placement.strategy.FixedPositions",
                    partitions=[],
                    cell_types=["pre", "post"],
                )
            ),
            connectivity=dict(
                connect=dict(
                    strategy="bsb.connectivity.AllToAll",
                    affinity=0.4,
                    presynaptic=dict(cell_types=["pre"]),
                    postsynaptic=dict(cell_types=["post"]),
                )
            ),
        )
        cfg.placement.fixed.positions = MPI.bcast(
            np.random.default_rng(0).random((80, 3)) * 90
        )
        cfg.rng.seed = seed
        return cfg

    def _connections(self, seed):
        network = Scaffold(self._cfg(seed), self.random_storage())
        network.compile(append=False, redo=False)
        pre, post = network.get_connectivity_set("connect").load_connections().all()
        order = np.lexsort((post[:, 0], pre[:, 0]))
        return pre[order], post[order]

    def test_same_seed_reproduces_connections(self):
        first_pre, first_post = self._connections(1234)
        again_pre, again_post = self._connections(1234)
        self.assertEqual(first_pre.shape, again_pre.shape, "same seed, same count")
        self.assertClose(first_pre, again_pre, "same seed must connect the same cells")
        self.assertClose(first_post, again_post, "same seed must connect the same cells")

    def test_different_seeds_differ(self):
        first_pre, _ = self._connections(1234)
        other_pre, _ = self._connections(4321)
        self.assertFalse(
            first_pre.shape == other_pre.shape and np.allclose(first_pre, other_pre),
            "different seeds must not produce the same connectome",
        )


class TestVoxelIntersectionContactsReproducibility(
    RandomStorageFixture, NumpyTestCase, unittest.TestCase, engine_name="hdf5"
):
    """
    A `contacts` distribution draws through `Distribution.draw`, which used to
    bypass the configured randomness entirely and draw from scipy's own unseeded
    default instead: which cells connect was reproducible, but how many synapses
    each pair formed was not.
    """

    def _cfg(self, seed):
        cfg = Configuration.default(
            cell_types=dict(
                pre=dict(
                    spatial=dict(radius=1, density=1, morphologies=[dict(names=["C"])])
                ),
                post=dict(
                    spatial=dict(radius=1, density=1, morphologies=[dict(names=["B"])])
                ),
            ),
            placement=dict(
                fixed_pre=dict(
                    strategy="bsb.placement.FixedPositions",
                    partitions=[],
                    cell_types=["pre"],
                    positions=[[0, 0, 0]],
                ),
                fixed_post=dict(
                    strategy="bsb.placement.FixedPositions",
                    partitions=[],
                    cell_types=["post"],
                    positions=[[0, 0, 0]],
                ),
            ),
            connectivity=dict(
                intersect=dict(
                    strategy="bsb.connectivity.VoxelIntersection",
                    presynaptic=dict(cell_types=["pre"]),
                    postsynaptic=dict(cell_types=["post"]),
                    # A distribution rather than a fixed count, so the number of
                    # contacts a pair forms is itself a draw.
                    contacts=dict(distribution="randint", low=1, high=6),
                )
            ),
        )
        cfg.rng.seed = seed
        return cfg

    def _save_morphologies(self, network):
        # A long branch (C) crossing a box (B) repeatedly, so many voxel pairs
        # overlap and `contacts` is drawn many times over -- reused from
        # TestVoxelIntersection.test_contacts.
        if MPI.get_rank():
            MPI.barrier()
            return
        mB = Morphology(
            [
                Branch(
                    [
                        [0, 0, 0],
                        [0, 0, 100],
                        [0, 100, 100],
                        [0, 100, 0],
                        [0, 0, 0],
                        [100, 0, 0],
                        [200, 0, 0],
                    ],
                    [1] * 7,
                )
            ]
        )
        network.morphologies.save("B", mB)
        mC = Morphology(
            [
                Branch(
                    (
                        b := [
                            [0, 0, 0],
                            [0, 25, 25],
                            [25, 0, 0],
                            [50, 0, 0],
                            [75, 0, 0],
                            [100, 0, 0],
                            [125, 0, 0],
                            [150, 0, 0],
                            [175, 0, 0],
                            [200, 0, 0],
                        ]
                    ),
                    [1] * len(b),
                )
            ]
        )
        network.morphologies.save("C", mC)
        MPI.barrier()

    def _connections(self, seed, storage):
        network = Scaffold(self._cfg(seed), storage)
        self._save_morphologies(network)
        network.compile(clear=True)
        pre, post = network.get_connectivity_set("intersect").load_connections().all()
        order = np.lexsort(np.concatenate([pre, post], axis=1).T)
        return pre[order], post[order]

    def test_same_seed_reproduces_contact_counts(self):
        first_pre, first_post = self._connections(1234, self.storage)
        again_pre, again_post = self._connections(1234, self.random_storage())
        self.assertEqual(
            first_pre.shape, again_pre.shape, "same seed must draw the same contacts"
        )
        self.assertClose(first_pre, again_pre, "same seed must pick the same contacts")
        self.assertClose(first_post, again_post, "same seed must pick the same contacts")

    def test_different_seeds_differ(self):
        first_pre, _ = self._connections(1234, self.storage)
        other_pre, _ = self._connections(4321, self.random_storage())
        self.assertFalse(
            first_pre.shape == other_pre.shape and np.allclose(first_pre, other_pre),
            "different seeds must not draw the same number of contacts",
        )
