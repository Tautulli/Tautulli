PREFIX = /app

install:
	mkdir -p $(PREFIX)/share/tautulli
	cp -r Tautulli.py CHANGELOG.md LICENSE data lib plexpy $(wildcard version.txt branch.txt) $(PREFIX)/share/tautulli/
	install -Dm755 package/flatpak/tautulli.sh $(PREFIX)/bin/tautulli
	install -Dm644 package/flatpak/com.tautulli.Tautulli.desktop -t $(PREFIX)/share/applications
	install -Dm644 package/flatpak/com.tautulli.Tautulli.metainfo.xml -t $(PREFIX)/share/metainfo
	install -Dm644 data/interfaces/default/images/logo-circle.svg $(PREFIX)/share/icons/hicolor/scalable/apps/com.tautulli.Tautulli.svg

.PHONY: install
