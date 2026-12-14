import unittest
from ebook_classify import title_key, companion_matches, validated_result, choose_batch

class ClassifierTest(unittest.TestCase):
    def test_same_folder_matching_and_no_title_collisions(self):
        def row(path):
            return dict(path=path, filename=path.split("/")[-1])
        books=[row("one/A Real_Book.epub"), row("one/ARealBook.mobi"), row("two/Report.epub")]
        pdfs=[row("one/a-real book.pdf"),row("elsewhere/ARealBook.pdf"),row("two/Report 2.pdf")]
        matches=companion_matches(books,pdfs)
        self.assertEqual(set(matches), {"one/a-real book.pdf"})
        self.assertEqual(len(matches["one/a-real book.pdf"]),2)
        self.assertNotEqual(title_key("Book 2.pdf"),title_key("Book.pdf"))

    def test_validate_grounded_output(self):
        evidence={"samples":[{"page":1,"text":"Book title and chapter one"}]}
        result=validated_result({"verdict":"likely_ebook","kind":"book","why":"Chapter headings",
                                 "title":"The Book","author":"","pages":[1]},evidence)
        self.assertEqual(result["status"],"likely_ebook")
        self.assertEqual(result["evidence_pages"],[1])
        for pages in ([], [50], ["1"]):
            with self.assertRaises(ValueError):
                validated_result({"verdict":"not_ebook","kind":"invoice","why":"Bill","pages":pages},evidence)
        with self.assertRaises(ValueError):
            validated_result({"verdict":"not_ebook","kind":"book","why":"x","pages":[1]},evidence)

    def test_batch_cap(self):
        self.assertEqual(choose_batch(range(10)),[0,1])

if __name__=="__main__":
    unittest.main()
