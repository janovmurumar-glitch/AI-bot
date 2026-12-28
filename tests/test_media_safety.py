import io
import unittest
import zipfile

from media_safety import LimitedMediaBuffer, MediaLimitExceeded, validate_office_archive


class MediaSafetyTests(unittest.TestCase):
    def test_large_declared_attachment_is_rejected_before_download(self):
        with self.assertRaises(MediaLimitExceeded):
            LimitedMediaBuffer(11, limit=10)

    def test_download_is_bounded_even_when_metadata_is_missing(self):
        buffer = LimitedMediaBuffer(limit=10)
        buffer.write(b"12345")
        buffer.write(b"67890")
        self.assertEqual(buffer.getvalue(), b"1234567890")
        with self.assertRaises(MediaLimitExceeded):
            buffer.write(b"x")

    def test_office_zip_validation_checks_unpacked_bytes_and_entries(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("a.xml", b"a" * 100)
            archive.writestr("b.xml", b"b" * 100)
        validate_office_archive(data.getvalue(), max_entries=2, max_unpacked_bytes=200)
        with self.assertRaises(MediaLimitExceeded):
            validate_office_archive(data.getvalue(), max_entries=1)
        with self.assertRaises(MediaLimitExceeded):
            validate_office_archive(data.getvalue(), max_unpacked_bytes=199)


if __name__ == "__main__":
    unittest.main()
