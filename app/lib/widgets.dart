// netinventory — small presentational widgets shared by the tabs.
import 'package:flutter/material.dart';
import 'theme.dart';

/// The app mark: a scanner hub with three discovered nodes. Drawn rather than
/// shipped as a raster so it stays crisp at every size the app renders it.
class BrandMark extends StatelessWidget {
  final double size;
  const BrandMark({super.key, this.size = 28});

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      width: size,
      height: size,
      child: CustomPaint(painter: _MarkPainter()),
    );
  }
}

class _MarkPainter extends CustomPainter {
  @override
  void paint(Canvas canvas, Size s) {
    final u = s.width / 96.0;
    final stroke = Paint()
      ..style = PaintingStyle.stroke
      ..strokeCap = StrokeCap.round
      ..color = Brand.teal;
    final fill = Paint()..color = Brand.teal;

    // rounded tile
    final r = RRect.fromRectAndRadius(
        Rect.fromLTWH(0, 0, s.width, s.height), Radius.circular(22 * u));
    canvas.drawRRect(r, Paint()..color = Brand.surfaceAlt);

    // discovery sweep
    stroke.strokeWidth = 2 * u;
    stroke.color = Brand.teal.withValues(alpha: .35);
    for (final rad in [26.0, 36.0]) {
      canvas.drawArc(
          Rect.fromCircle(center: Offset(48 * u, 62 * u), radius: rad * u),
          3.34, 2.5, false, stroke);
    }

    // links hub → devices
    stroke.strokeWidth = 1.9 * u;
    stroke.color = Brand.teal.withValues(alpha: .6);
    for (final p in [Offset(26, 30), Offset(70, 30), Offset(48, 26)]) {
      canvas.drawLine(Offset(48 * u, 48 * u), Offset(p.dx * u, p.dy * u), stroke);
    }

    // devices
    stroke.strokeWidth = 2.3 * u;
    stroke.color = Brand.teal;
    for (final rect in [
      Rect.fromLTWH(17, 20, 18, 13),
      Rect.fromLTWH(61, 20, 18, 13),
    ]) {
      canvas.drawRRect(
          RRect.fromRectAndRadius(
              Rect.fromLTWH(rect.left * u, rect.top * u, rect.width * u,
                  rect.height * u),
              Radius.circular(2.5 * u)),
          stroke);
    }
    canvas.drawRRect(
        RRect.fromRectAndRadius(
            Rect.fromLTWH(42 * u, 12 * u, 12 * u, 17 * u), Radius.circular(3 * u)),
        stroke);

    // hub
    canvas.drawCircle(Offset(48 * u, 48 * u), 9.5 * u,
        Paint()..color = Brand.surfaceAlt);
    canvas.drawCircle(Offset(48 * u, 48 * u), 9.5 * u, stroke..strokeWidth = 2.6 * u);
    canvas.drawCircle(Offset(48 * u, 48 * u), 3.4 * u, fill);

    // inventory rows
    final bar = Paint()
      ..color = Brand.teal
      ..strokeCap = StrokeCap.round
      ..strokeWidth = 2.6 * u;
    canvas.drawLine(Offset(33 * u, 79 * u), Offset(63 * u, 79 * u), bar);
    bar.color = Brand.teal.withValues(alpha: .45);
    bar.strokeWidth = 2.2 * u;
    canvas.drawLine(Offset(40 * u, 86 * u), Offset(56 * u, 86 * u), bar);
  }

  @override
  bool shouldRepaint(covariant CustomPainter oldDelegate) => false;
}

/// Four-bar Wi-Fi strength meter. Reads at a glance where a dBm number doesn't.
class SignalBars extends StatelessWidget {
  final String signal; // good | fair | weak
  final int? rssi;
  const SignalBars({super.key, required this.signal, this.rssi});

  int get _filled => switch (signal) {
        'good' => 4,
        'fair' => 3,
        'weak' => 1,
        _ => 0,
      };

  Color get color => switch (signal) {
        'good' => Brand.good,
        'fair' => Brand.fair,
        'weak' => Brand.weak,
        _ => Brand.offline,
      };

  @override
  Widget build(BuildContext context) {
    if (rssi == null) {
      return Text('—',
          style: TextStyle(fontSize: 12, color: Brand.offline.withValues(alpha: .8)));
    }
    return Row(mainAxisSize: MainAxisSize.min, children: [
      for (var i = 0; i < 4; i++)
        Container(
          width: 3,
          height: 5.0 + i * 3,
          margin: const EdgeInsets.only(right: 2),
          decoration: BoxDecoration(
            color: i < _filled ? color : color.withValues(alpha: .18),
            borderRadius: BorderRadius.circular(1.5),
          ),
        ),
      const SizedBox(width: 5),
      Text('$rssi',
          style: TextStyle(
              fontSize: 12,
              height: 1,
              color: color,
              fontWeight: signal == 'weak' ? FontWeight.w700 : FontWeight.w500,
              fontFeatures: const [FontFeature.tabularFigures()])),
    ]);
  }
}

/// One number plus its label. Used in the header strip.
class StatPill extends StatelessWidget {
  final String value, label;
  final Color color;
  final IconData icon;
  const StatPill(
      {super.key,
      required this.value,
      required this.label,
      required this.color,
      required this.icon});

  @override
  Widget build(BuildContext context) {
    final onSurface = Theme.of(context).colorScheme.onSurface;
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 11, vertical: 7),
      decoration: BoxDecoration(
        color: Theme.of(context).colorScheme.surface,
        borderRadius: BorderRadius.circular(9),
        border: Border.all(color: color.withValues(alpha: .28)),
      ),
      child: Row(mainAxisSize: MainAxisSize.min, children: [
        Icon(icon, size: 14, color: color),
        const SizedBox(width: 7),
        Text(value,
            style: TextStyle(
                fontSize: 15,
                height: 1,
                fontWeight: FontWeight.w700,
                color: onSurface,
                fontFeatures: const [FontFeature.tabularFigures()])),
        const SizedBox(width: 5),
        Text(label,
            style: TextStyle(
                fontSize: 11.5, height: 1, color: onSurface.withValues(alpha: .55))),
      ]),
    );
  }
}

/// Small square glyph tile for a device category.
class CategoryBadge extends StatelessWidget {
  final String category;
  final bool dim;
  const CategoryBadge({super.key, required this.category, this.dim = false});

  @override
  Widget build(BuildContext context) {
    final tint = dim ? Brand.offline : categoryTint(category);
    return Container(
      width: 30,
      height: 30,
      decoration: BoxDecoration(
        color: tint.withValues(alpha: .14),
        borderRadius: BorderRadius.circular(8),
      ),
      child: Icon(categoryIcon(category), size: 17, color: tint),
    );
  }
}

// --- Shared by every tab, so the same thing looks the same everywhere --------

/// A device's status: online, offline, or grey for gone (defunct) and unknown.
/// The web pages' statusColor.
Color statusColor(Object? status) => switch ('${status ?? ''}') {
      'online' => Brand.good,
      'offline' => Brand.fair,
      _ => Brand.offline,
    };

/// The small round mark before a name. A [ring] is for what has no status to
/// show, such as an appliance that Sense detects.
class StatusDot extends StatelessWidget {
  final Color color;
  final double size;
  final bool ring;
  const StatusDot(this.color, {super.key, this.size = 8, this.ring = false});
  StatusDot.of(Object? status, {super.key, this.size = 8})
      : color = statusColor(status),
        ring = false;

  @override
  Widget build(BuildContext context) => Container(
        width: size,
        height: size,
        decoration: BoxDecoration(
            shape: BoxShape.circle,
            border: ring ? Border.all(color: color, width: 1.5) : null,
            color: ring ? null : color),
      );
}

/// A word on its own tint: 'guest', 'alert', 'Home'.
class Tag extends StatelessWidget {
  final String text;
  final Color color;
  const Tag(this.text, this.color, {super.key});

  @override
  Widget build(BuildContext context) => Container(
        padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 1),
        decoration: BoxDecoration(
            color: color.withValues(alpha: .16), borderRadius: BorderRadius.circular(6)),
        child: Text(text,
            style: TextStyle(fontSize: 10.5, color: color, fontWeight: FontWeight.w600)),
      );
}

/// A detail sheet's line: a label and its value, or a dash.
class KeyValue extends StatelessWidget {
  final String label, value;
  final double labelWidth;
  const KeyValue(this.label, this.value, {super.key, this.labelWidth = 76});

  @override
  Widget build(BuildContext context) => Padding(
        padding: const EdgeInsets.symmetric(vertical: 2),
        child: Row(crossAxisAlignment: CrossAxisAlignment.start, children: [
          SizedBox(
              width: labelWidth,
              child: Text(label, style: TextStyle(color: Brand.offline, fontSize: 12.5))),
          Expanded(child: Text(value.isEmpty ? '—' : value, style: const TextStyle(fontSize: 13))),
        ]),
      );
}

/// A list's search box. It shows the [text] it filters by, also when the tab
/// is opened again, and has a button that clears it.
class SearchField extends StatefulWidget {
  final String text, hint;
  final ValueChanged<String> onChanged;
  const SearchField({super.key, required this.text, required this.hint, required this.onChanged});

  @override
  State<SearchField> createState() => _SearchFieldState();
}

class _SearchFieldState extends State<SearchField> {
  late final _c = TextEditingController(text: widget.text);

  @override
  void didUpdateWidget(SearchField old) {
    super.didUpdateWidget(old);
    if (_c.text.trim() != widget.text.trim()) _c.text = widget.text; // changed from outside
  }

  @override
  void dispose() {
    _c.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => TextField(
        controller: _c,
        style: const TextStyle(fontSize: 13),
        decoration: InputDecoration(
          prefixIcon: const Icon(Icons.search_rounded, size: 17),
          prefixIconConstraints: const BoxConstraints(minWidth: 34, minHeight: 30),
          suffixIcon: widget.text.isEmpty
              ? null
              : IconButton(
                  tooltip: 'Clear search',
                  padding: EdgeInsets.zero,
                  icon: const Icon(Icons.close_rounded, size: 16),
                  onPressed: () {
                    _c.clear();
                    widget.onChanged('');
                  }),
          suffixIconConstraints: const BoxConstraints(minWidth: 34, minHeight: 30),
          hintText: widget.hint,
        ),
        onChanged: widget.onChanged,
      );
}

/// A group's line in a list; a tap folds the group. A long [label] is cut
/// short instead of pushing the rest off the screen.
class GroupHeader extends StatelessWidget {
  final String label, note, count;
  final String? alert; // in red, after the count: '2 low'
  final bool collapsed;
  final VoidCallback onTap;
  const GroupHeader(
      {super.key,
      required this.label,
      this.note = '',
      required this.count,
      this.alert,
      required this.collapsed,
      required this.onTap});

  @override
  Widget build(BuildContext context) {
    final dim = TextStyle(
        fontSize: 11.5, color: Theme.of(context).colorScheme.onSurface.withValues(alpha: .5));
    return Semantics(
      button: true,
      expanded: !collapsed,
      child: InkWell(
        onTap: onTap,
        child: Container(
          color: Brand.surfaceAlt,
          padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
          child: LayoutBuilder(builder: (context, box) => Row(children: [
            Icon(collapsed ? Icons.chevron_right_rounded : Icons.expand_more_rounded,
                size: 18, color: Brand.teal),
            const SizedBox(width: 6),
            Expanded(
              child: Row(children: [
                Flexible(
                  child: Text(label,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: const TextStyle(fontSize: 13, fontWeight: FontWeight.w700)),
                ),
                if (note.isNotEmpty) ...[
                  const SizedBox(width: 8),
                  Flexible(
                      child: Text(note, maxLines: 1, overflow: TextOverflow.ellipsis, style: dim)),
                ],
              ]),
            ),
            const SizedBox(width: 8),
            ConstrainedBox(
                constraints: BoxConstraints(maxWidth: box.maxWidth * .5),
                child: Text(count, maxLines: 1, overflow: TextOverflow.ellipsis, style: dim)),
            if (alert != null) ...[
              const SizedBox(width: 8),
              Text(alert!,
                  style: TextStyle(fontSize: 11.5, color: Brand.weak, fontWeight: FontWeight.w600)),
            ],
          ])),
        ),
      ),
    );
  }
}

/// A message where a list would be: nothing here, or a load that failed,
/// which has a Retry. Scrolls, so a pull to refresh works on it too.
class MessageView extends StatelessWidget {
  final String text;
  final String? detail;
  final IconData? icon;
  final Future<void> Function()? onRetry;
  const MessageView(this.text, {super.key, this.detail, this.icon, this.onRetry});

  @override
  Widget build(BuildContext context) => LayoutBuilder(
        builder: (context, box) => SingleChildScrollView(
          physics: const AlwaysScrollableScrollPhysics(),
          child: ConstrainedBox(
            constraints: BoxConstraints(
                minHeight: box.hasBoundedHeight ? box.maxHeight : 0, minWidth: double.infinity),
            child: Padding(
              padding: const EdgeInsets.all(24),
              child: Column(mainAxisAlignment: MainAxisAlignment.center, children: [
                if (icon != null) ...[
                  Icon(icon, size: 36, color: Brand.offline),
                  const SizedBox(height: 12),
                ],
                Text(text, textAlign: TextAlign.center, style: const TextStyle(fontSize: 13.5)),
                if (detail != null) ...[
                  const SizedBox(height: 8),
                  Text(detail!,
                      textAlign: TextAlign.center,
                      style: TextStyle(fontSize: 12, color: Brand.offline)),
                ],
                if (onRetry != null) ...[
                  const SizedBox(height: 14),
                  FilledButton(onPressed: onRetry, child: const Text('Retry')),
                ],
              ]),
            ),
          ),
        ),
      );
}
