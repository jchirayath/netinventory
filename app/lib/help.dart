// Help: the docs this copy serves (GET /api/help), shown in the app. The
// markdown is drawn by a small renderer: headings, paragraphs, lists, code
// blocks, tables (as monospace) and **bold** / `code` inline.
import 'package:flutter/material.dart';

import 'api.dart';
import 'theme.dart';
import 'widgets.dart';

// --- Pure helpers (unit-tested) ----------------------------------------------

/// One block of a markdown document.
class MdBlock {
  final String kind; // h1 h2 h3 p li code
  final String text;
  final int indent;
  const MdBlock(this.kind, this.text, {this.indent = 0});
  @override
  String toString() => '$kind:$text';
}

/// Split markdown into blocks. Tables and fenced code stay as code.
List<MdBlock> parseMarkdown(String md) {
  final out = <MdBlock>[];
  final para = <String>[];
  void flush() {
    if (para.isNotEmpty) out.add(MdBlock('p', para.join(' ')));
    para.clear();
  }

  final lines = md.replaceAll('\r\n', '\n').split('\n');
  for (var i = 0; i < lines.length; i++) {
    final l = lines[i];
    final t = l.trim();
    if (t.startsWith('```')) {
      flush();
      final code = <String>[];
      for (i++; i < lines.length && !lines[i].trim().startsWith('```'); i++) {
        code.add(lines[i]);
      }
      out.add(MdBlock('code', code.join('\n')));
      continue;
    }
    if (t.startsWith('|')) {
      flush();
      final rows = <String>[];
      for (; i < lines.length && lines[i].trim().startsWith('|'); i++) {
        if (!RegExp(r'^\|[\s:|-]+\|$').hasMatch(lines[i].trim())) rows.add(lines[i].trim());
      }
      i--;
      out.add(MdBlock('code', rows.join('\n')));
      continue;
    }
    final h = RegExp(r'^(#{1,6})\s+(.*)$').firstMatch(t);
    if (h != null) {
      flush();
      out.add(MdBlock('h${h.group(1)!.length.clamp(1, 3)}', h.group(2)!));
      continue;
    }
    final li = RegExp(r'^(\s*)([-*+]|\d+[.)])\s+(.*)$').firstMatch(l);
    if (li != null) {
      flush();
      out.add(MdBlock('li', li.group(3)!, indent: li.group(1)!.length ~/ 2));
      continue;
    }
    if (t.isEmpty) {
      flush();
      continue;
    }
    if (out.isNotEmpty && out.last.kind == 'li' && para.isEmpty && l.startsWith('  ')) {
      final last = out.removeLast();
      out.add(MdBlock('li', '${last.text} $t', indent: last.indent));
      continue;
    }
    para.add(t.startsWith('>') ? t.substring(1).trim() : t);
  }
  flush();
  return out;
}

/// Inline spans: **bold**, `code`, [text](link) -> text. Other marks stay.
List<(String, String)> inlineRuns(String s) {
  final out = <(String, String)>[];
  final re = RegExp(r'\*\*(.+?)\*\*|`([^`]+)`|\[([^\]]+)\]\([^)]*\)');
  var at = 0;
  for (final m in re.allMatches(s)) {
    if (m.start > at) out.add(('', s.substring(at, m.start)));
    if (m.group(1) != null) {
      out.add(('b', m.group(1)!));
    } else if (m.group(2) != null) {
      out.add(('code', m.group(2)!));
    } else {
      out.add(('', m.group(3)!));
    }
    at = m.end;
  }
  if (at < s.length) out.add(('', s.substring(at)));
  return out;
}

// --- Screens -----------------------------------------------------------------

class HelpScreen extends StatefulWidget {
  final Api api;
  const HelpScreen({super.key, required this.api});
  @override
  State<HelpScreen> createState() => _HelpScreenState();
}

class _HelpScreenState extends State<HelpScreen> {
  List<dynamic>? _docs;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _load() async {
    try {
      final d = await widget.api.helpIndex();
      if (mounted) setState(() { _docs = d; _error = null; });
    } catch (e) {
      if (mounted) {
        setState(() => _error = e is ApiError && e.notFound ? 'This copy has no Help yet (update netinventory on it).' : '$e');
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: const Text('Help')),
      body: _error != null
          ? MessageView(_error!, onRetry: _load)
          : _docs == null
              ? const Center(child: CircularProgressIndicator())
              : ListView(children: [
                  for (final d in _docs!.cast<Map>())
                    ListTile(
                      leading: const Icon(Icons.article_outlined),
                      title: Text('${d['title']}'),
                      trailing: const Icon(Icons.chevron_right_rounded),
                      onTap: () => Navigator.push(context,
                          MaterialPageRoute(builder: (_) => _HelpDoc(api: widget.api, id: '${d['id']}', title: '${d['title']}'))),
                    ),
                ]),
    );
  }
}

class _HelpDoc extends StatelessWidget {
  final Api api;
  final String id, title;
  const _HelpDoc({required this.api, required this.id, required this.title});

  TextSpan _spans(String s, TextStyle base) => TextSpan(style: base, children: [
        for (final (k, t) in inlineRuns(s))
          TextSpan(
              text: t,
              style: k == 'b'
                  ? const TextStyle(fontWeight: FontWeight.w700)
                  : k == 'code'
                      ? TextStyle(fontFamily: 'Menlo', fontSize: (base.fontSize ?? 14) - 1, backgroundColor: Brand.surfaceAlt)
                      : null),
      ]);

  Widget _block(BuildContext context, MdBlock b) {
    final on = Theme.of(context).colorScheme.onSurface;
    switch (b.kind) {
      case 'h1':
      case 'h2':
      case 'h3':
        final size = {'h1': 21.0, 'h2': 17.0, 'h3': 15.0}[b.kind]!;
        return Padding(
            padding: EdgeInsets.only(top: b.kind == 'h1' ? 4 : 14, bottom: 4),
            child: Text.rich(_spans(b.text, TextStyle(fontSize: size, fontWeight: FontWeight.w700, color: on))));
      case 'li':
        return Padding(
          padding: EdgeInsets.only(left: 6.0 + 14 * b.indent, bottom: 3),
          child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
            Text('•  ', style: TextStyle(color: Brand.teal)),
            Expanded(child: Text.rich(_spans(b.text, TextStyle(fontSize: 13.5, height: 1.4, color: on)))),
          ]),
        );
      case 'code':
        return Container(
          margin: const EdgeInsets.symmetric(vertical: 6),
          padding: const EdgeInsets.all(10),
          decoration: BoxDecoration(color: Brand.surfaceAlt, borderRadius: BorderRadius.circular(6)),
          child: SingleChildScrollView(
            scrollDirection: Axis.horizontal,
            child: SelectableText(b.text, style: const TextStyle(fontFamily: 'Menlo', fontSize: 11.5)),
          ),
        );
      default:
        return Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: Text.rich(_spans(b.text, TextStyle(fontSize: 13.5, height: 1.45, color: on))));
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(title: Text(title)),
      body: FutureBuilder<Map<String, dynamic>>(
        future: api.helpDoc(id),
        builder: (c, s) {
          if (s.hasError) return Padding(padding: const EdgeInsets.all(20), child: Text('${s.error}'));
          if (!s.hasData) return const Center(child: CircularProgressIndicator());
          final blocks = parseMarkdown('${s.data!['markdown'] ?? ''}');
          return SelectionArea(
            child: ListView(
              padding: const EdgeInsets.fromLTRB(16, 8, 16, 32),
              children: [for (final b in blocks) _block(c, b)],
            ),
          );
        },
      ),
    );
  }
}
