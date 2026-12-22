# -*- coding: utf-8 -*-
"""订单核对界面：只有明确操作才解除 UNKNOWN，并正确记录订单号。"""
from __future__ import annotations

import os
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch

from order_review_dialog import OrderReviewDialog
from state import OrderJournal, PHASE_ORDERED, PHASE_RESOLVED_NO_ORDER, PHASE_UNKNOWN


def _tk_available() -> bool:
    try:
        root = tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(_tk_available(), "Tk display not available")
class OrderReviewDialogTest(unittest.TestCase):
    def test_confirm_no_order_and_ordered_are_persisted(self):
        root = tk.Tk()
        root.withdraw()
        root.log = lambda *args, **kwargs: None
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(os.path.join(tmp, "orders.db"))
            rid1 = journal.create_run("账号1", "key1", mode="sale", train_code="V1159", seat="硬座")
            journal.update(rid1, PHASE_UNKNOWN, error="等待分配超时")
            rid2 = journal.create_run("账号1", "key2", mode="sale", train_code="Z166", seat="硬座")
            journal.update(rid2, PHASE_UNKNOWN, error="等待分配超时")
            dialog = OrderReviewDialog(root, journal)
            try:
                with patch("order_review_dialog.messagebox.askyesno", return_value=True):
                    dialog._resolve_no_order(rid1)
                self.assertEqual(journal.get(rid1).phase, PHASE_RESOLVED_NO_ORDER)
                record = journal.get(rid2)
                with patch("order_review_dialog.simpledialog.askstring", return_value="E123456"):
                    dialog._resolve_ordered(record)
                resolved = journal.get(rid2)
                self.assertEqual(resolved.phase, PHASE_ORDERED)
                self.assertEqual(resolved.order_id, "E123456")
            finally:
                dialog.destroy()
                root.destroy()

    def test_cancel_keep_unknown(self):
        root = tk.Tk()
        root.withdraw()
        root.log = lambda *args, **kwargs: None
        with tempfile.TemporaryDirectory() as tmp:
            journal = OrderJournal(os.path.join(tmp, "orders.db"))
            rid = journal.create_run("账号1", "key", mode="sale")
            journal.update(rid, PHASE_UNKNOWN)
            dialog = OrderReviewDialog(root, journal)
            try:
                with patch("order_review_dialog.messagebox.askyesno", return_value=False):
                    dialog._resolve_no_order(rid)
                self.assertEqual(journal.get(rid).phase, PHASE_UNKNOWN)
            finally:
                dialog.destroy()
                root.destroy()


if __name__ == "__main__":
    unittest.main()
