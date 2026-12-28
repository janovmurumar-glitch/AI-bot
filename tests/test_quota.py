import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch
from quota import daily_quota_enabled, finish_quota, request_units, valid_stars_payment

class QuotaTests(unittest.TestCase):
    def test_feature_flag_is_safe_by_default(self):
        with patch.dict(os.environ, {"AI_DAILY_QUOTA_V2": ""}):
            self.assertFalse(daily_quota_enabled())
        with patch.dict(os.environ, {"AI_DAILY_QUOTA_V2":"true"}):
            self.assertTrue(daily_quota_enabled())

    def test_request_units_are_weighted_once(self):
        self.assertEqual(request_units(), 1)
        for arg in ("photo","document","audio","generated_file"):
            self.assertEqual(request_units(**{arg: True}),2)
        self.assertEqual(request_units(photo=True,generated_file=True),2)

    def test_stars_validates_payer_amount_currency_and_payload(self):
        products = {"student": {"stars":185}}
        self.assertEqual(valid_stars_payment(products,"stars:student:77","XTR",185,77),"student")
        for payload,currency,amount,user in [
            ("stars:student:78","XTR",185,77),
            ("stars:student:77","XTR",1,77),
            ("stars:student:77","USD",185,77),
            ("stars:other:77","XTR",185,77),
            ("stars:student:77:extra","XTR",185,77),
        ]:
            self.assertIsNone(valid_stars_payment(products,payload,currency,amount,user))

    def test_settlement_retries_without_changing_request_identity(self):
        mock = AsyncMock(side_effect=[RuntimeError("temporary"), {"status":"refunded"}])
        with patch("quota.rpc",mock):
            asyncio.run(finish_quota(77,"message:77:11",False))
        self.assertEqual(mock.await_count,2)
        self.assertEqual(mock.await_args_list[0],mock.await_args_list[1])
        self.assertEqual(mock.await_args.kwargs,{})
        self.assertEqual(mock.await_args.args[1]["p_delivered"],False)

if __name__=="__main__":
    unittest.main()
