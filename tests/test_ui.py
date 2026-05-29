from __future__ import annotations

import unittest

from app.ui import _make_unique_column_names


class UITestCase(unittest.TestCase):
    def test_make_unique_column_names_for_join_result(self) -> None:
        columns = ["id", "name", "country", "id", "customer_id", "amount", "year"]

        unique_columns = _make_unique_column_names(columns)

        self.assertEqual(
            unique_columns,
            ["id", "name", "country", "id_2", "customer_id", "amount", "year"],
        )


if __name__ == "__main__":
    unittest.main()
