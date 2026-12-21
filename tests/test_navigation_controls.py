import unittest
from pathlib import Path


class NavigationControlTests(unittest.TestCase):
    def test_warehouse_store_overhead_replaces_tariff_label(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        costs = (root / "erp" / "costs.py").read_text(encoding="utf-8")

        self.assertIn("海外仓杂费+店铺维度费用", html)
        self.assertIn('"label": "海外仓杂费+店铺维度费用"', costs)
        self.assertNotIn("<span>关税 <small>按售价</small></span>", html)

    def test_all_secondary_pages_have_a_dashboard_return_control(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        script = (root / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('id="backDashboard"', html)
        self.assertIn('type="button"', html.split('id="backDashboard"', 1)[0][-120:])
        self.assertIn("$('#backDashboard').hidden=name==='dashboard'||name==='financial'", script)
        self.assertIn("$('#backDashboard').onclick=()=>setPage('dashboard')", script)

    def test_financial_profit_has_a_dedicated_sidebar_entry(self):
        root = Path(__file__).resolve().parents[1]
        html = (root / "static" / "index.html").read_text(encoding="utf-8")
        script = (root / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('data-page="financial"', html)
        self.assertIn('id="dashboardPanelTitle"', html)
        self.assertIn("const actualPage=name==='financial'?'dashboard':name", script)
        self.assertIn("financial:'财务实际利润'", script)
        self.assertIn("$('#dashBasis').value=name==='financial'?'financial':'estimated'", script)
        self.assertIn("name==='financial'?'财务利润明细':'商品表现汇总'", script)

    def test_dashboard_and_financial_tables_support_sorting_every_column(self):
        root = Path(__file__).resolve().parents[1]
        script = (root / "static" / "app.js").read_text(encoding="utf-8")
        styles = (root / "static" / "styles.css").read_text(encoding="utf-8")

        self.assertIn("sortedDashboardRows", script)
        self.assertIn("setDashboardSort", script)
        self.assertIn("data-sort-key", script)
        self.assertIn("dashboardSort:{estimated:", script)
        self.assertIn("financial:{key:null,direction:'asc'}", script)
        self.assertIn("fee_gap", script)
        self.assertIn("row.profit_cny", script)
        self.assertIn("sortableHeader('状态','status'", script)
        self.assertIn(".sort-button", styles)


if __name__ == "__main__":
    unittest.main()
