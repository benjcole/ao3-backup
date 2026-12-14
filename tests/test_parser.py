"""Unit tests for AO3 login, Marked for Later, single-chapter, and multi-chapter HTML parsing."""

from __future__ import annotations

import unittest

from ao3_archive.parser import (
    extract_authenticity_token,
    is_logged_in_html,
    parse_chapter_index_html,
    parse_marked_for_later_page,
    parse_work_html,
)

SAMPLE_LOGIN_HTML = """
<!DOCTYPE html>
<html>
<body>
  <form action="/users/login" method="post">
    <input type="hidden" name="authenticity_token" value="csrf-secret-token-12345" />
    <input type="text" name="user[login]" />
    <input type="password" name="user[password]" />
  </form>
</body>
</html>
"""

SAMPLE_MARKED_FOR_LATER_HTML = """
<!DOCTYPE html>
<html>
<body>
  <div id="greeting">
    <a href="/users/logout">Log Out</a>
  </div>
  <ol class="reading work index group">
    <li id="work_1001" class="reading work blurb group">
      <div class="header module">
        <h4 class="heading">
          <a href="/works/1001">Starlight Over Piltover</a> by
          <a rel="author" href="/users/hextech_scribe/pseuds/hextech_scribe">hextech_scribe</a>
        </h4>
        <p class="datetime">12 Dec 2026</p>
      </div>
      <dl class="stats">
        <dt class="words">Words:</dt><dd class="words">14,250</dd>
        <dt class="chapters">Chapters:</dt><dd class="chapters"><a href="/works/1001/chapters/2002">2</a>/4</dd>
      </dl>
      <h4 class="viewed heading">
        <span>Last visited:</span> 10 Dec 2026 (Minor edits made since then.)
        <form><input type="submit" value="Mark as Read" /></form>
      </h4>
    </li>

    <li class="reading work blurb group deleted">
      <h4 class="viewed heading">This has been deleted, sorry!</h4>
    </li>

    <li id="work_1002" class="reading work blurb group">
      <div class="header module">
        <h4 class="heading">
          <a href="/works/1002">Coffee at Midnight</a> by
          <a rel="author" href="/users/nightowl">nightowl</a>
        </h4>
        <p class="datetime">01 Nov 2026</p>
      </div>
      <dl class="stats">
        <dt class="words">Words:</dt><dd class="words">3,800</dd>
        <dt class="chapters">Chapters:</dt><dd class="chapters">1/1</dd>
      </dl>
    </li>
  </ol>

  <ol class="pagination actions">
    <li><span class="current">1</span></li>
    <li><a href="/users/testuser/readings?page=2&amp;show=to-read">2</a></li>
    <li class="next"><a rel="next" href="/users/testuser/readings?page=2&amp;show=to-read">Next →</a></li>
  </ol>
</body>
</html>
"""

SAMPLE_MULTI_CHAPTER_WORK_HTML = """
<!DOCTYPE html>
<html>
<body>
<div id="main">
  <style type="text/css">
    #workskin .chat-bubble { font-family: monospace; color: #1d5aa6; }
  </style>

  <dl class="work meta group">
    <dt class="rating tags">Rating:</dt>
    <dd class="rating tags"><ul class="commas"><li><a class="tag" href="/tags/Mature/works">Mature</a></li></ul></dd>
    <dt class="warning tags">Archive Warning:</dt>
    <dd class="warning tags"><ul class="commas"><li><a class="tag" href="/tags/No%20Archive%20Warnings%20Apply/works">No Archive Warnings Apply</a></li></ul></dd>
    <dt class="category tags">Category:</dt>
    <dd class="category tags"><ul class="commas"><li><a class="tag" href="/tags/F*s*F/works">F/F</a></li></ul></dd>
    <dt class="fandom tags">Fandom:</dt>
    <dd class="fandom tags"><ul class="commas"><li><a class="tag" href="/tags/Arcane/works">Arcane: League of Legends (Cartoon 2021)</a></li></ul></dd>
    <dt class="relationship tags">Relationships:</dt>
    <dd class="relationship tags"><ul class="commas"><li><a class="tag" href="/tags/Caitlyn*s*Vi/works">Caitlyn/Vi (League of Legends)</a></li></ul></dd>
    <dt class="character tags">Characters:</dt>
    <dd class="character tags"><ul class="commas"><li><a class="tag" href="/tags/Vi/works">Vi (League of Legends)</a></li><li><a class="tag" href="/tags/Caitlyn/works">Caitlyn (League of Legends)</a></li></ul></dd>
    <dt class="freeform tags">Additional Tags:</dt>
    <dd class="freeform tags"><ul class="commas"><li><a class="tag" href="/tags/Slow%20Burn/works">Slow Burn</a></li><li><a class="tag" href="/tags/Hurt*s*Comfort/works">Hurt/Comfort</a></li></ul></dd>
    <dt class="language">Language:</dt>
    <dd class="language">English</dd>
    <dt class="series">Series:</dt>
    <dd class="series">
      <span class="series">
        <a class="previous" href="/works/999">← Previous Work</a>
        <span class="position">Part 2 of <a href="/series/555">Undercity Chronicles</a></span>
        <a class="next" href="/works/1005">Next Work →</a>
      </span>
    </dd>
    <dt class="stats">Stats:</dt>
    <dd class="stats">
      <dl class="stats">
        <dt class="published">Published:</dt><dd class="published">2026-11-20</dd>
        <dt class="status">Updated:</dt><dd class="status">2026-12-12</dd>
        <dt class="words">Words:</dt><dd class="words">14,250</dd>
        <dt class="chapters">Chapters:</dt><dd class="chapters">2/4</dd>
        <dt class="comments">Comments:</dt><dd class="comments">84</dd>
        <dt class="kudos">Kudos:</dt><dd class="kudos">1,420</dd>
        <dt class="bookmarks">Bookmarks:</dt><dd class="bookmarks">310</dd>
        <dt class="hits">Hits:</dt><dd class="hits">19,800</dd>
      </dl>
    </dd>
  </dl>

  <div id="workskin">
    <div class="preface group">
      <h2 class="title heading">
        Starlight Over Piltover
        <img alt="(Restricted)" title="Restricted" src="/images/lockblue.png" />
      </h2>
      <h3 class="byline heading">
        <a rel="author" href="/users/hextech_account/pseuds/hextech_scribe">hextech_scribe</a>
      </h3>
      <div class="summary module">
        <h3 class="heading">Summary:</h3>
        <blockquote class="userstuff"><p>Rain falls across the bridge between two cities.</p></blockquote>
      </div>
      <div class="notes module">
        <h3 class="heading">Notes:</h3>
        <blockquote class="userstuff"><p>Written for winter solstice week!</p></blockquote>
      </div>
    </div>

    <div id="chapters" role="article">
      <div class="chapter" id="chapter-1">
        <div class="chapter preface group">
          <h3 class="title"><a href="/works/1001/chapters/90001">Chapter 1</a>: The Clockwork Tower</h3>
          <div id="notes" class="notes module">
            <h3 class="heading">Notes:</h3>
            <blockquote class="userstuff"><p>Chapter 1 specific note.</p></blockquote>
          </div>
        </div>
        <div class="userstuff module" role="article">
          <h3 class="landmark heading" id="work">Chapter Text</h3>
          <p>The gears turned silently above the upper district.</p>
          <p class="chat-bubble">Meet me by the observatory at midnight.</p>
        </div>
      </div>

      <div class="chapter" id="chapter-2">
        <div class="chapter preface group">
          <h3 class="title"><a href="/works/1001/chapters/90002">Chapter 2</a>: Neon Fog</h3>
          <div class="summary module">
            <blockquote class="userstuff"><p>Down in the lanes.</p></blockquote>
          </div>
        </div>
        <div class="userstuff module" role="article">
          <h3 class="landmark heading" id="work">Chapter Text</h3>
          <p>Phosphorescent mist drifted along the iron catwalks.</p>
        </div>
        <div class="chapter preface group">
          <div class="end notes module" id="chapter_2_endnotes">
            <blockquote class="userstuff"><p>Next chapter soon!</p></blockquote>
          </div>
        </div>
      </div>
    </div>

    <div class="afterword preface group">
      <div id="work_endnotes" class="end notes module">
        <h3 class="heading">Notes:</h3>
        <blockquote class="userstuff"><p>Thanks for reading so far!</p></blockquote>
      </div>
    </div>
  </div>
</div>
</body>
</html>
"""

SAMPLE_SINGLE_CHAPTER_WORK_HTML = """
<!DOCTYPE html>
<html>
<body>
<div id="main">
  <dl class="work meta group">
    <dt class="rating tags">Rating:</dt>
    <dd class="rating tags"><ul class="commas"><li><a class="tag" href="/tags/General%20Audiences/works">General Audiences</a></li></ul></dd>
    <dt class="fandom tags">Fandom:</dt>
    <dd class="fandom tags"><ul class="commas"><li><a class="tag" href="/tags/Original%20Work/works">Original Work</a></li></ul></dd>
    <dt class="stats">Stats:</dt>
    <dd class="stats">
      <dl class="stats">
        <dt class="published">Published:</dt><dd class="published">2026-11-01</dd>
        <dt class="words">Words:</dt><dd class="words">3,800</dd>
        <dt class="chapters">Chapters:</dt><dd class="chapters">1/1</dd>
      </dl>
    </dd>
  </dl>
  <div id="workskin">
    <div class="preface group">
      <h2 class="title heading">Coffee at Midnight</h2>
      <h3 class="byline heading"><a rel="author" href="/users/nightowl">nightowl</a></h3>
    </div>
    <div id="chapters">
      <div class="userstuff" role="article">
        <h3 class="landmark heading" id="work">Work Text:</h3>
        <p>The espresso machine hissed softly in the quiet cafe.</p>
      </div>
    </div>
  </div>
</div>
</body>
</html>
"""


class ParserTestCase(unittest.TestCase):
    def test_authenticity_token_and_login_state(self) -> None:
        self.assertEqual(
            extract_authenticity_token(SAMPLE_LOGIN_HTML), "csrf-secret-token-12345"
        )
        self.assertFalse(is_logged_in_html(SAMPLE_LOGIN_HTML))
        self.assertTrue(is_logged_in_html(SAMPLE_MARKED_FOR_LATER_HTML))

    def test_parse_marked_for_later_page(self) -> None:
        stubs, has_next, total_pages = parse_marked_for_later_page(
            SAMPLE_MARKED_FOR_LATER_HTML
        )
        self.assertTrue(has_next)
        self.assertEqual(total_pages, 2)
        self.assertEqual(len(stubs), 3)

        first = stubs[0]
        self.assertEqual(first.work_id, 1001)
        self.assertEqual(first.title, "Starlight Over Piltover")
        self.assertEqual(first.updated_date, "2026-12-12")
        self.assertEqual(first.chapters_count, 2)
        self.assertEqual(first.chapters_expected, 4)
        self.assertEqual(first.words, 14250)
        self.assertIn("Last visited: 10 Dec 2026", first.last_visited_text)

        self.assertTrue(stubs[1].is_deleted)

        third = stubs[2]
        self.assertEqual(third.work_id, 1002)
        self.assertEqual(third.chapters_count, 1)
        self.assertEqual(third.chapters_expected, 1)

    def test_parse_multi_chapter_work(self) -> None:
        work = parse_work_html(SAMPLE_MULTI_CHAPTER_WORK_HTML, 1001)
        self.assertEqual(work["work_id"], 1001)
        self.assertEqual(work["title"], "Starlight Over Piltover")
        self.assertTrue(work["is_restricted"])
        self.assertFalse(work["is_complete"])
        self.assertEqual(work["chapters_count"], 2)
        self.assertEqual(work["chapters_expected"], 4)
        self.assertEqual(work["words"], 14250)
        self.assertEqual(work["ao3_kudos"], 1420)
        self.assertEqual(work["ao3_hits"], 19800)
        self.assertEqual(
            work["authors"],
            [{"author_name": "hextech_account", "pseud_name": "hextech_scribe"}],
        )
        self.assertIn("Caitlyn/Vi (League of Legends)", work["tags"]["relationship"])
        self.assertIn("Hurt/Comfort", work["tags"]["freeform"])
        self.assertIn("#workskin .chat-bubble", work["workskin_css"])

        # Series
        self.assertEqual(len(work["series"]), 1)
        s = work["series"][0]
        self.assertEqual(s["series_id"], 555)
        self.assertEqual(s["part_number"], 2)
        self.assertEqual(s["prev_work_id"], 999)
        self.assertEqual(s["next_work_id"], 1005)

        # Work preface vs Chapter preface separation
        self.assertIn("Rain falls across the bridge", work["summary_html"])
        self.assertIn("winter solstice week", work["start_notes_html"])
        self.assertIn("Thanks for reading so far", work["end_notes_html"])

        self.assertEqual(len(work["chapters"]), 2)
        ch1, ch2 = work["chapters"]
        self.assertEqual(ch1["title"], "The Clockwork Tower")
        self.assertEqual(ch1["ao3_chapter_id"], 90001)
        self.assertIn("Chapter 1 specific note", ch1["start_notes_html"])
        self.assertNotIn("Chapter Text", ch1["content_html"])  # landmark stripped!
        self.assertIn("observatory at midnight", ch1["content_html"])

        self.assertEqual(ch2["title"], "Neon Fog")
        self.assertEqual(ch2["ao3_chapter_id"], 90002)
        self.assertIn("Phosphorescent mist", ch2["content_html"])
        self.assertIn("Next chapter soon", ch2["end_notes_html"])

    def test_parse_single_chapter_work(self) -> None:
        work = parse_work_html(SAMPLE_SINGLE_CHAPTER_WORK_HTML, 1002)
        self.assertEqual(work["title"], "Coffee at Midnight")
        self.assertTrue(work["is_complete"])
        self.assertEqual(len(work["chapters"]), 1)
        self.assertNotIn("Work Text:", work["chapters"][0]["content_html"])
        self.assertIn("espresso machine hissed", work["chapters"][0]["content_html"])

    def test_parse_chapter_index_html(self) -> None:
        nav_html = """
        <html><body>
          <ol class="chapter index group">
            <li><a href="/works/1001/chapters/90001">1. The Clockwork Tower</a> <span class="datetime">(2026-11-20)</span></li>
            <li><a href="/works/1001/chapters/90002">2. Neon Fog</a> <span class="datetime">(2026-12-12)</span></li>
          </ol>
        </body></html>
        """
        count, latest = parse_chapter_index_html(nav_html)
        self.assertEqual(count, 2)
        self.assertEqual(latest, "2026-12-12")


if __name__ == "__main__":
    unittest.main()
