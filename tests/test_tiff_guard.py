"""Exercise TIFF metadata and reader fallback without allocating a large image."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import peek_server as server


def tiff(*shapes, pages=1):
    series = Mock(axes="CYX", levels=[Mock(shape=shape) for shape in shapes])
    return Mock(series=[series], is_ome=True, ome_metadata="<OME/>", pages=[None] * pages)


class TiffGuard(unittest.TestCase):
    def setUp(self):
        readers = patch.multiple(server, tifffile=Mock(), zarr=MagicMock(), openslide=None,
                                 Image=MagicMock(), is_pyramid_tiff=Mock(return_value=True))
        readers.start()
        self.addCleanup(readers.stop)

    def test_rejects_before_aszarr_and_closes_file(self):
        for shape in [(3, 100_000, 120_000), (1, 20_001, 32), (1, 32, 20_001)]:
            with self.subTest(shape=shape):
                handle = server.tifffile.TiffFile.return_value = tiff(shape)
                with self.assertRaisesRegex(server.OversizedFlatImage, "no pyramid"):
                    server.TiffPyramidSource("flat.ome.tif")
                handle.series[0].aszarr.assert_not_called()
                handle.close.assert_called_once_with()
        server.zarr.open.assert_not_called()

    def test_inclusive_edge_and_real_levels_are_allowed(self):
        for shapes in [((1, 10, 20_000),), ((3, 60_000, 90_000), (3, 30_000, 45_000))]:
            with self.subTest(shapes=shapes):
                handle = server.tifffile.TiffFile.return_value = tiff(*shapes)
                source = server.TiffPyramidSource("slide.tif")
                self.assertEqual((source.height, source.width), shapes[0][1:])
                self.assertEqual(len(source.levels), len(shapes))
                handle.series[0].aszarr.assert_called_once_with()

    def test_ome_metadata_can_hide_a_valid_pyramid(self):
        first = tiff((1, 40_000, 60_000), pages=2)
        alt = tiff((1, 40_000, 60_000), (1, 20_000, 30_000))
        server.tifffile.TiffFile.side_effect = [first, alt]
        source = server.TiffPyramidSource("slide.ome.tif")
        first.close.assert_called_once_with()
        self.assertEqual(source.downs, [1, 2])
        self.assertIs(source.tif, alt)

    def test_openslide_can_recover_a_pyramid_but_pillow_cannot(self):
        server.tifffile.TiffFile.return_value = tiff((1, 30_000, 40_000))
        server.openslide = MagicMock()
        slide = server.openslide.OpenSlide.return_value
        slide.dimensions, slide.level_count, slide.properties = (40_000, 30_000), 2, {}
        with patch.object(server, "DeepZoomGenerator", create=True) as zoom:
            zoom.return_value.level_dimensions = [(20_000, 15_000), slide.dimensions]
            zoom.return_value.level_count = 2
            self.assertIsInstance(server.open_source("slide.tif"), server.SlideSource)
        slide.level_count = 1
        with self.assertRaises(server.OversizedFlatImage):
            server.open_source("slide.tif")
        slide.close.assert_called_once_with()
        server.Image.open.assert_not_called()

    def test_no_decode_on_open_or_thumbnail_even_with_only_pillow(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "flat.ome.tif"
            path.touch()
            app = server.App(root)
            server.tifffile.TiffFile.return_value = tiff((1, 2_000, 30_000))
            img = server.Image.open.return_value.__enter__.return_value
            img.format, img.size = "TIFF", (30_000, 2_000)
            for use_tiff in [True, False]:
                with self.subTest(use_tiff=use_tiff):
                    server.is_pyramid_tiff.return_value = use_tiff
                    for operation in (app.info, app.thumb):
                        with self.assertRaises(server.OversizedFlatImage):
                            operation(path.name)
                    if use_tiff:
                        server.Image.open.assert_not_called()
                    img.load.assert_not_called()
                    img.convert.assert_not_called()


@unittest.skipUnless(server.tifffile and server.Image, "Requires TIFF, Zarr and Pillow")
class TiffIntegration(unittest.TestCase):
    def test_flat_and_pyramidal_ome_tiff(self):
        # Cross the edge limit with a narrow strip so the real readers can run in CI.
        pixels = server.numpy.zeros((64, 20_032), dtype="uint8")
        options = dict(tile=(64, 64), photometric="minisblack")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            server.tifffile.imwrite(root / "flat.ome.tif", pixels, ome=True, **options)
            with server.tifffile.TiffWriter(root / "pyramid.ome.tif", ome=True) as writer:
                writer.write(pixels, subifds=1, **options)
                writer.write(pixels[::2, ::2], subfiletype=1, **options)
            app = server.App(root)
            for operation in (app.info, app.thumb):
                with self.assertRaises(server.OversizedFlatImage):
                    operation("flat.ome.tif")
            self.assertEqual(app.info("pyramid.ome.tif")["props"]["levels"], 2)
            source = app.sources.get(app.resolve("pyramid.ome.tif"))
            try:
                self.assertTrue(app.thumb("pyramid.ome.tif"))
            finally:
                source.tif.close()


if __name__ == "__main__":
    unittest.main()
