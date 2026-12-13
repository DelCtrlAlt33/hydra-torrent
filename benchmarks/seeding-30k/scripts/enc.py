import json, time, sys
d = json.load(open(sys.argv[1], encoding='utf-8'))
for label, kw in [("indent=2", dict(indent=2)), ("compact", dict(separators=(',', ':'))), ("default", {})]:
    t = time.perf_counter()
    with open("out.json", "w", encoding="utf-8") as f:
        json.dump(d, f, **kw)
    a = time.perf_counter() - t
    t = time.perf_counter()
    with open("out.json", "w", encoding="utf-8") as f:
        f.write(json.dumps(d, **kw))
    b = time.perf_counter() - t
    import os
    print(f"{label:9} dump {a:.2f}s  dumps+write {b:.2f}s  {os.path.getsize('out.json')/1e6:.1f} MB")
