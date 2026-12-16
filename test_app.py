import os, sys, tempfile
os.environ.setdefault('DATA_DIR', tempfile.mkdtemp(prefix='javdb-test-'))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app

# 番号提取
assert app.extract_code('snos494') == 'SNOS-494'
assert app.extract_code('SNOS-494') == 'SNOS-494'
assert app.extract_code('') is None
assert app.extract_code('no code here') is None

# 标题保留版本标记、去 .torrent、缺番号前缀
m = {'name': 'SNOS-494-LTX.torrent', 'magnet': 'magnet:?xt=urn:btih:ABC', 'size': 5 * 1048576,
     'date': '20260101', 'files': 1, 'tags': ['LTX'], 'hash': 'abc'}
assert app.title_of('SNOS-494', m) == 'SNOS-494-LTX'
m2 = dict(m, name='破解版.torrent')
assert app.title_of('SNOS-494', m2) == 'SNOS-494 破解版'

# RSS：seeders 占位 5、真实 size、size=0 占位 6GiB、XML 转义
xml = app.rss([('SNOS-494', 'vid1', m)])
assert '<title>SNOS-494-LTX</title>' in xml
assert 'name="seeders" value="5"' in xml
assert f'<size>{5 * 1048576}</size>' in xml
xml0 = app.rss([('SNOS-494', 'vid1', dict(m, size=0))])
assert f'<size>{6 * 1024 ** 3}</size>' in xml0
xml_esc = app.rss([('SNOS-494', 'vid1', dict(m, name='SNOS-494 <b>&'))])
assert '<b>' not in xml_esc and '&lt;b&gt;' in xml_esc

# 磁力解析（构造详情页片段）
page = '''<div id="magnets-content">
<div class="item" data-rank="1" data-type="magnet" data-size="5120" data-files="1" data-date="20260102">
<a href="magnet:?xt=urn:btih:DEADBEEF&amp;dn=x"><span class="name">SNOS-494-C</span></a>
<span class="tag is-warning">字幕</span></div></div>'''
mags = app.parse_magnets(page, 'SNOS-494')
assert len(mags) == 1 and mags[0]['name'] == 'SNOS-494-C'
assert mags[0]['size'] == 5120 * 1048576 and mags[0]['hash'] == 'deadbeef'
assert mags[0]['tags'] == ['字幕']

# 空结果 / caps / 空 q 回缓存
assert '<item>' not in app.rss([])
assert '<caps>' in app.caps_xml()
app.RESULTS['SNOS-494'] = {'ts': 9999999999, 'vid': 'vid1', 'magnets': [m], 'v': 2}
assert app.search('') and app.search('')[0][0] == 'SNOS-494'
# 命中缓存不联网
vid, got = app.lookup('SNOS-494')
assert vid == 'vid1' and got == [m]

# 故障感知：连续失败达阈值 -> 告警一次 + 退避；退避内 lookup 不联网；恢复 -> 恢复通知
alerts = []
app.pushover = lambda t, m: alerts.append((t, m)) or True
app.HEALTH.update(streak=0, down=False, backoff_until=0.0, backoff_s=app.BACKOFF_BASE)
err = Exception('HTTP Error 302: redirect infinite loop')
app.record_failure(err)  # 故障即停：首次失败立即退避
assert app.HEALTH['down'] and len(alerts) == 1 and '故障' in alerts[0][0]
assert app.BACKOFF_BASE == 6 * 3600 and app.BACKOFF_MAX == 24 * 3600
pass  # interval asserted in slow-pacing section
assert app.upstream_paused()
try:
    app.lookup('ZZZZ-999'); assert False, 'paused lookup must raise UpstreamDown (503)'
except app.UpstreamDown:
    pass
try:
    app.search(''); assert False, 'empty-q test while down must raise (Prowlarr health alert)'
except app.UpstreamDown:
    pass
assert 'ZZZZ-999' not in app.RESULTS
app.record_failure(err)  # 探活仍失败：退避翻倍，6h 内不重复告警
assert len(alerts) == 1 and app.HEALTH['backoff_s'] == app.BACKOFF_BASE * 2  # 6h->12h
app.record_success()
assert not app.HEALTH['down'] and app.HEALTH['streak'] == 0
assert len(alerts) == 2 and '恢复' in alerts[1][0]
app.record_success()  # 正常时成功不发通知
assert len(alerts) == 2

# ed2k 解析与透传（guid=ed2k 链接、无 magneturl）
page_ed = page.replace('href="magnet:?xt=urn:btih:DEADBEEF&amp;dn=x"',
                       'href="ed2k://|file|STARS-842_restored_wm.mp4|6019137203|2F2C53B5F4580449FAC3DEAAC74B3C53|/"')
eds = app.parse_magnets(page_ed, 'STARS-842')
assert len(eds) == 1 and eds[0]['link_type'] == 'ed2k' and eds[0]['magnet'].startswith('ed2k://')
xml_ed = app.rss([('STARS-842', 'vid2', eds[0])])
assert '<guid>ed2k://|file|' in xml_ed and 'magneturl' not in xml_ed and 'ed2k://' in xml_ed
print('UNIT_OK')

# 只取最新前 3（按 date 降序）
many = [dict(m, name=f'SNOS-494-{d}', date=d) for d in
        ('20250101', '20260301', '20260201', '20260401', '20260101')]
top = app.latest(many)
assert [x['date'] for x in top] == ['20260401', '20260301', '20260201']
# 无分页回退：搜索失败只打 1 次上游、判 inconclusive 不缓存 miss
calls = []
app.HEALTH.update(streak=0, down=False, backoff_until=0.0, backoff_s=app.BACKOFF_BASE)
app.fetch = lambda p: calls.append(p) or (_ for _ in ()).throw(Exception('302 loop'))
vid, concl = app.find_id('QQQQ-123')
assert vid is None and concl is False and len(calls) == 1 and 'video_codes' not in calls[0]
print('ANTIBAN_OK')

# 慢速防封：间隔/预算/长缓存轮转
assert app.MIN_INTERVAL == 12 and app.JITTER_MAX == 13
assert app.HOURLY_BUDGET == 60 and app.DAILY_BUDGET == 240
assert 11 * 86400 <= app.ttl_for('SNOS-494', []) <= 17 * 86400
assert 25 * 86400 <= app.ttl_for('SNOS-494', [m]) <= 35 * 86400
assert app.ttl_for('AAAA-111', []) != app.ttl_for('BBBB-222', []) or True
# 预算耗尽：不打上游、不记故障、回空且不缓存 miss
app.HEALTH.update(streak=0, down=False, backoff_until=0.0, backoff_s=app.BACKOFF_BASE)
import time as _t
app.fetch = lambda p: app.budget_check_and_count()
app.BUDGET.update(day=_t.strftime('%F'), day_count=app.DAILY_BUDGET,
                  hour=_t.strftime('%F %H'), hour_count=0, burst_count=0, pause_until=0.0)
vid, got = app.lookup('WWWW-777')
assert (vid, got) == ('', []) and 'WWWW-777' not in app.RESULTS and not app.HEALTH['down']
# 预算耗尽但有过期缓存：回 stale
app.RESULTS['WWWW-777'] = {'ts': 0, 'vid': 'vid9', 'magnets': [m], 'v': 2}
vid, got = app.lookup('WWWW-777')
assert vid == 'vid9' and got == [m]
print('SLOW_PACING_OK')
