import unittest
from decimal import Decimal
from context_video_frames import offsets, frame_pts

class VideoFrameTest(unittest.TestCase):
    def test_explicit_offsets_must_be_unique_nonnegative_and_inside_clip(self):
        self.assertEqual(offsets(["2","0","1.25"], Decimal("3.5")), [Decimal("0"),Decimal("1.25"),Decimal("2")])
        for rejected in (["-1"], ["3.5"], ["nan"], ["1","1.0"], ["1e99999"]):
            with self.assertRaises(ValueError, msg=rejected):
                offsets(rejected,Decimal("3.5"))
    def test_source_pts_is_read_from_decoder_frame_not_input_metadata(self):
        x=b'Metadata: pts_time:999\n[Parsed_showinfo_2 @ 000ABC] n: 0 pts: 1250 pts_time:1.25 duration:1000 duration_time:1\n'
        self.assertEqual(frame_pts(x),Decimal("1.25"))
        with self.assertRaises(ValueError):frame_pts(b'Metadata: pts_time:999')
    def test_does_not_claim_duplicate_decoded_frame_presentation_times(self):
        from context_video_frames import validate_pts
        with self.assertRaises(ValueError):validate_pts(Decimal("1.1"),Decimal("1.0"),Decimal("1.1"))

if __name__=="__main__":unittest.main()
