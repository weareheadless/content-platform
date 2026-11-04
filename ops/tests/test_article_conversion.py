from ops.import_casamigo_articles import convert


def types(document):
    return [node['type'] for node in document['root']['children']]


def test_headings_paragraphs_and_inline_formatting():
    document, unsupported, _, _ = convert(
        '<div><h2 style="x">Title</h2><p>Plain <strong>bold</strong> and <em>italic</em>.</p></div>')
    assert types(document) == ['heading', 'paragraph']
    assert document['root']['children'][0]['tag'] == 'h2'
    paragraph = document['root']['children'][1]['children']
    assert [node['text'] for node in paragraph] == ['Plain ', 'bold', ' and ', 'italic', '.']
    assert paragraph[1]['format'] == 1 and paragraph[3]['format'] == 2
    assert unsupported == []


def test_links_keep_url_and_children():
    document, _, _, _ = convert('<p><a href="/blog/x">Read</a></p>')
    link = document['root']['children'][0]['children'][0]
    assert link['type'] == 'link'
    assert link['fields']['url'] == '/blog/x'
    assert link['children'][0]['text'] == 'Read'


def test_lists_become_lexical_lists():
    document, _, _, _ = convert('<ul><li>One</li><li>Two</li></ul>')
    node = document['root']['children'][0]
    assert node['type'] == 'list' and node['listType'] == 'bullet'
    assert [item['type'] for item in node['children']] == ['listitem', 'listitem']


def test_unsupported_structures_are_reported_not_dropped_silently():
    document, unsupported, styles, images = convert(
        '<div style="a"><img src="https://example.test/a.png" alt="A"><iframe src="x"></iframe><p>Text</p></div>')
    assert unsupported == ['iframe'], 'img is represented as an upload node, not dropped'
    assert images == [{'src': 'https://example.test/a.png', 'alt': 'A'}]
    assert styles >= 1
    assert types(document) == ['upload', 'paragraph']
    assert document['root']['children'][0]['_src'] == 'https://example.test/a.png'


def test_empty_document_is_still_valid_lexical():
    document, _, _, _ = convert('<div></div>')
    assert document['root']['children'] == []
    assert document['root']['type'] == 'root'


def test_anchor_without_destination_keeps_its_text_inline():
    document, _, _, _ = convert('<p>Before <a>styled text</a> after</p>')
    paragraph = document['root']['children'][0]['children']
    assert [node['type'] for node in paragraph] == ['text', 'text', 'text']
    assert ''.join(node['text'] for node in paragraph) == 'Before styled text after'
