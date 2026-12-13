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
app.RESULTS['SNOS-494'] = {'ts': 9999999999, 'vid': 'vid1', 'magnets': [m]}
assert app.search('') and app.search('')[0][0] == 'SNOS-494'
# 命中缓存不联网
vid, got = app.lookup('SNOS-494')
assert vid == 'vid1' and got == [m]

print('UNIT_OK')
