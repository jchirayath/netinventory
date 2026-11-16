// Shared plumbing for edits: asking for the agent's passcode when it wants
// one, and turning a refused write into a sentence.
import 'package:flutter/material.dart';

import 'api.dart';

/// Run a write; when the agent wants the passcode, ask (twice at most) and
/// retry. A passcode that works is handed to [Api.setPasscode] to be saved.
Future<WriteResult> writeWithPasscode(
  BuildContext context,
  Api api,
  Future<WriteResult> Function() send,
) async {
  var r = await send();
  for (var i = 0; i < 2 && r.needsPasscode; i++) {
    if (!context.mounted) break;
    final p = await askPasscode(context, api.passcode, retry: i > 0);
    if (p == null) break;
    final before = api.passcode;
    api.passcode = p;
    r = await send();
    if (!r.needsPasscode) {
      api.setPasscode(p);
    } else {
      api.passcode = before;
    }
  }
  return r;
}

Future<String?> askPasscode(
  BuildContext context,
  String current, {
  bool retry = false,
}) {
  final ctrl = TextEditingController(text: current);
  return showDialog<String>(
    context: context,
    builder: (c) => AlertDialog(
      title: Text(retry ? 'Wrong passcode' : 'Passcode'),
      content: TextField(
        controller: ctrl,
        obscureText: true,
        autofocus: true,
        decoration: const InputDecoration(
          helperText: 'Set on the agent with: netinv set-passcode',
        ),
        onSubmitted: (v) => Navigator.pop(c, v),
      ),
      actions: [
        TextButton(
          onPressed: () => Navigator.pop(c),
          child: const Text('Cancel'),
        ),
        FilledButton(
          onPressed: () => Navigator.pop(c, ctrl.text),
          child: const Text('OK'),
        ),
      ],
    ),
  );
}

String explainWrite(WriteResult r) => r.needsSignIn
    ? 'Sign in with Microsoft again, then retry'
    : r.status == 403
    ? 'Agent is read-only: restart it with netinv serve --allow-write'
    : r.status == 429
    ? 'Too many wrong passcodes; try again in a few minutes'
    : r.status == 401
    ? 'The agent needs its passcode for edits'
    : r.error;

void say(BuildContext context, String msg) =>
    ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(msg)));
