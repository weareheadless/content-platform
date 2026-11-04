from ops.isolate_asset_referer import rewrite


def test_subresource_elements_get_the_policy():
    source = ('<img src="/a.png" alt="A"><script src="/a.js"></script>'
              '<source srcset="/b.webp"><iframe src="/c"></iframe>')
    updated, count = rewrite(source)
    assert count == 4
    assert updated.count('referrerpolicy="no-referrer"') == 4


def test_links_forms_and_inline_markup_keep_their_referer():
    source = ('<a href="/blog">Read</a><form action="/search"></form>'
              '<img alt="no source"><script>var x = 1</script>')
    updated, count = rewrite(source)
    assert count == 0 and updated == source


def test_an_existing_policy_is_not_overridden():
    source = '<img src="/a.png" referrerpolicy="origin">'
    assert rewrite(source) == (source, 0)


def test_rewrite_is_idempotent():
    once, _ = rewrite('<img src="/a.png">')
    twice, count = rewrite(once)
    assert twice == once and count == 0
