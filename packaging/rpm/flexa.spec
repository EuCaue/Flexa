%global appid io.github.eucaue.flexa
%global debug_package %{nil}
Name:           flexa
Version:        1.2.11
Release:        1%{?dist}
Summary:        Convert Windows cursor themes to Linux format
License:        GPL-3.0-or-later
URL:            https://github.com/eucaue/flexa
Source0:        %{url}/archive/v%{version}/%{name}-%{version}.tar.gz
BuildRequires:  meson
BuildRequires:  ninja-build
BuildRequires:  gettext
BuildRequires:  desktop-file-utils
BuildRequires:  libappstream-glib
BuildRequires:  python3-devel
BuildRequires:  gtk4-devel >= 4.10.0
BuildRequires:  libadwaita-devel >= 1.5.0
BuildRequires:  gobject-introspection-devel
BuildRequires:  glib2-devel
BuildRequires:  python3-gobject
Requires:       python3
Requires:       python3-gobject
Requires:       gtk4 >= 4.10.0
Requires:       libadwaita >= 1.5.0
Requires:       python3-win2xcur

%description
Flexa is a simple GNOME application that converts Windows cursor themes
(.cur and .ani files) to the Linux XCursor format. It provides a clean,
intuitive interface following the GNOME Human Interface Guidelines.

%prep
%setup -q

%build
%meson
%meson_build

%install
%meson_install
%find_lang %{name}

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/%{appid}.desktop

%files -f %{name}.lang
%license COPYING
%{_datadir}/licenses/%{appid}/
%doc README.md
%{_bindir}/flexa
%{_datadir}/%{name}/
%{_datadir}/applications/%{appid}.desktop
%{_datadir}/metainfo/%{appid}.metainfo.xml
%{_datadir}/glib-2.0/schemas/%{appid}.gschema.xml
%{_datadir}/dbus-1/services/%{appid}.service
%{_datadir}/icons/hicolor/scalable/apps/%{appid}.svg
%{_datadir}/icons/hicolor/symbolic/apps/%{appid}-symbolic.svg

%changelog
* Fri Jan 01 2027 caue <caue@fedora> - 1.2.11-1
- Fix pixelated cursors on GNOME 51 when a converted theme is scaled
- Bundle the Windows tab icon so it shows with any icon theme
- Explain how to apply a converted theme on Linux

* Fri Dec 25 2026 caue <caue@fedora> - 1.2.10-1
- Ask for an output folder on the first Linux to Windows conversion in Flatpak
- Drop the Documents folder permission from the Flatpak
- Show real folder paths instead of document portal paths

* Sun Nov 08 2026 caue <caue@fedora> - 1.2.9-1
- Refresh the fallback theme list after conversions
- Keep Preferences responsive with large theme lists
- Remove deleted or invalid fallback themes
- Show host cursor themes inside Flatpak fallback lists
* Mon Nov 02 2026 caue <caue@fedora> - 1.2.8-1
- Keep spinners animating after switching tabs
- Report failures when opening the output folder
* Mon Nov 02 2026 caue <caue@fedora> - 1.2.7-1
- Restart spinner animations across a frame after switching tabs
* Mon Nov 02 2026 caue <caue@fedora> - 1.2.6-1
- Keep conversion spinners animating after switching tabs
* Mon Nov 02 2026 caue <caue@fedora> - 1.2.5-1
- Add new GNOME app icon and symbolic variant
* Tue May 26 2026 caue <caue@fedora> - 1.0.0-1
- Initial package
