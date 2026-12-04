"""Print the scraper log with phone numbers hidden (the repo and its logs are public).
    python mask_log.py scraper_log.txt [out.txt]"""
import re
import sys

PHONE = re.compile(r"(?<!\d)(\+?6?0)(\d)[\d\- ]{6,11}\d(?!\d)")


def mask(text):
    return PHONE.sub(lambda m: m.group(1) + m.group(2) + "XXXXXXXX", text)


def main(src, out=None):
    try:
        text = open(src, encoding="utf-8", errors="replace").read()
    except FileNotFoundError:
        print("(tiada log)")
        return 0
    masked = mask(text)
    if out:
        open(out, "w", encoding="utf-8").write(masked)
    print(masked[-60000:])
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:3]))
