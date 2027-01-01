import unittest

from cron.flow_local_cards import format_preview


class LocalCardsTest(unittest.TestCase):
    def test_prepared_list_reaches_display(self):
        from cron.flow_drafts import prepare
        candidate = dict(id='id', revision='rev', thread='t', source_ids=['chat'],
                         kind='local_preview', summary='Before Friday',
                         facts={'preview': 'Install checklist\n- Confirm access\n- Test backup'})
        result = prepare(candidate, 10)
        self.assertIn('Title("Install checklist")', result['card'] or '')
        self.assertIn('Text("• Confirm access")', result['card'])
        self.assertIn('Test backup', result['text'])
        self.assertEqual(result['cardText'], 'Before Friday')

    def test_local_checklist(self):
        result = format_preview('Backup checklist', ['Verify snapshot', 'Check free space'], 'Before upgrading')
        self.assertEqual(set(result), {'text', 'card', 'cardText'})
        self.assertIn('Text("• Verify snapshot")', result['card'])
        self.assertEqual(result['text'], 'Backup checklist\n\nBefore upgrading\n\n• Verify snapshot\n• Check free space')

    def test_comparison_escapes_literal_content(self):
        item = 'Open now: "workspace" \\ local\nOpen later: café 🧪'
        result = format_preview('Compare local options', [item], 'Pick a time')
        self.assertIn(r'\"workspace\" \\ local\nOpen later: café 🧪', result['card'])
        self.assertIn(item, result['text'])

    def test_overlong_and_empty_cards_fall_back(self):
        for items in (['🧪' * 3000], ['x' * 1500], ['']):
            with self.subTest(items_length=len(items[0])):
                result = format_preview('Review', items, 'Local work')
                self.assertEqual(set(result), {'text'})
                self.assertIn(items[0], result['text'])
