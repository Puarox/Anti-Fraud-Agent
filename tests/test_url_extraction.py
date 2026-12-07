"""URL 候选提取：裸域名补协议、带协议原样保留、避免误报。"""

import unittest

from jinjing.intake.cases import create_case


class UrlExtractionTest(unittest.TestCase):
    def test_bare_domain_is_normalized(self):
        manifest = create_case("我在 27PG.com 上充值了")
        self.assertEqual(manifest["url_candidates"], ["https://27pg.com"])

    def test_bare_domain_keeps_path(self):
        manifest = create_case("看 www.test-cn.cn/login 这个页面")
        self.assertIn("https://www.test-cn.cn/login", manifest["url_candidates"])

    def test_scheme_url_is_kept(self):
        manifest = create_case("链接 http://10.0.0.7:8080/login?token=abc")
        self.assertIn("http://10.0.0.7:8080/login?token=abc", manifest["url_candidates"])

    def test_numbers_and_files_are_not_urls(self):
        manifest = create_case("版本 1.2.3，文件 a.txt，金额 3000 元")
        self.assertEqual(manifest["url_candidates"], [])


if __name__ == "__main__":
    unittest.main()
