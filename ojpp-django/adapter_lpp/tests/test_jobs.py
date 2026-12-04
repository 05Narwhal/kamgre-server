from django.test import SimpleTestCase

from adapter_lpp import jobs


class UnwrittenTests(SimpleTestCase):
    def setUp(self):
        jobs._written.clear()

    def test_a_report_already_stored_is_not_written_again(self):
        rows = [(('t1', 1, 2, 90), {'vehicle_id': 7}), (('t1', 5, 6, 0), {'vehicle_id': 8})]
        self.assertEqual(jobs.unwritten(rows), [{'vehicle_id': 7}, {'vehicle_id': 8}])
        jobs._written.update({7: ('t1', 1, 2, 90), 8: ('t0', 5, 6, 0)})
        # vehicle 7 repeats its report; vehicle 8 sent a new one
        self.assertEqual(jobs.unwritten(rows), [{'vehicle_id': 8}])
