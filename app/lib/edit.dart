// Shared plumbing for edits: turning a refused write into a sentence. Who may
// edit is decided by the server; a write it refuses comes back with its
// reason, which is what the user sees.
import 'package:flutter/material.dart';

import 'api.dart';

String explainWrite(WriteResult r) => r.needsSignIn
    ? 'Sign in with Microsoft again, then retry'
    : r.body['error'] != null
    ? r.error // the server's own words, including a view-only refusal
    : r.status == 403
    ? 'You can view this agent but not edit it'
    : r.error;

void say(BuildContext context, String msg) =>
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(msg)));

/// A small "View only" mark for where edit controls would be.
class ViewOnlyNote extends StatelessWidget {
  const ViewOnlyNote({super.key});
  @override
  Widget build(BuildContext context) {
    final c = Theme.of(context).colorScheme.onSurface.withValues(alpha: .5);
    return Row(mainAxisSize: MainAxisSize.min, children: [
      Icon(Icons.visibility_outlined, size: 13, color: c),
      const SizedBox(width: 4),
      Text('View only', style: TextStyle(fontSize: 11.5, color: c)),
    ]);
  }
}
