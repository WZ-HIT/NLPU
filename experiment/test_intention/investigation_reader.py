"""Opt-in v2 wrapper. C/D share static scope and audit; C search stays byte-identical."""
import argparse
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
if __package__:
    from . import reader, dynamic_view, dynamic_view_v2, scope_view
else:
    import legacy_read as reader
    import scope_view
    # C has no dynamic module; importing it is conditional below.


def main(argv=None, root=None, repository=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    root = Path(root) if root else Path(__file__).resolve().parent
    repository = Path(repository) if repository else root.parent
    directory = None
    if argv[:1] == ['--audit-directory']:
        if len(argv) < 3:
            raise ValueError('AUDIT_DIRECTORY_AND_COMMAND_REQUIRED')
        directory, argv = Path(argv[1]), argv[2:]
        if directory.resolve().is_relative_to(root.resolve()):
            raise ValueError('AUDIT_MUST_BE_OUTSIDE_READ_ONLY_MATERIAL')
    group = json.loads((root/'manifest.json').read_text())['material_group']
    stream = io.StringIO()
    with redirect_stdout(stream):
        code = dispatch(argv, root, repository, group)
    output = stream.getvalue()
    if directory is not None and code == 0:
        import investigation
        sequence = investigation.observe(directory, argv, json.loads(output))
        # Keep stdout page/cursors and their byte budget intact. The tiny receipt
        # on stderr tells the Agent which query_seq a continuation note refers to.
        print(json.dumps({'audit_seq': sequence}), file=sys.stderr)
    print(output, end='')
    return code


def dispatch(argv, root, repository, group):
    dynamic = group == 'D' and argv and argv[0] in ('shared', 'trace')
    if not dynamic and (not argv or argv[0] != 'scope'):
        import v1_read
        return v1_read.main(argv, root, repository)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['scope', 'shared', 'trace'])
    parser.add_argument('id', nargs='?')
    parser.add_argument('--with', dest='other')
    parser.add_argument('--path', action='append', default=[])
    parser.add_argument('--kind', choices=scope_view.KINDS)
    parser.add_argument('--depth', type=int, default=2)
    parser.add_argument('--instance')
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument('--limit', type=int, default=8)
    parser.add_argument('--max-bytes', type=int, default=6000)
    args = parser.parse_args(argv)
    if args.offset < 0 or args.depth < 0:
        parser.error('Nonnegative offset and depth required')
    if args.command == 'scope':
        if not args.path or not args.kind or args.id or args.other or args.instance or args.depth != 2:
            parser.error('scope requires --path and --kind only, plus paging options')
    elif (not args.id or args.path or args.kind or
          args.command == 'trace' and args.other or
          args.command == 'shared' and (args.depth != 2 or args.instance)):
        parser.error('Invalid options for dynamic query')
    try:
        with reader.connect(root) as evidence:
            if args.command == 'scope':
                rows = scope_view.rows(root, evidence, args.path, args.kind)
            else:
                if __package__:
                    from . import dynamic_view, dynamic_view_v2
                else:
                    import dynamic_view
                    import dynamic_view_v2
                with dynamic_view.connect(root) as db:
                    rows = (dynamic_view_v2.shared_rows(db, evidence, args.id, args.other)
                            if args.command == 'shared' else
                            dynamic_view_v2.trace_rows(root, db, args.id, args.depth, args.instance))
            print(reader.encoded(reader.page(rows, args.offset, args.limit, args.max_bytes)))
        return 0
    except (ValueError, OSError, reader.sqlite3.Error) as exc:
        print(json.dumps({'error': type(exc).__name__, 'message': str(exc)[:300]}))
        return 1


if __name__ == '__main__':
    sys.exit(main())
