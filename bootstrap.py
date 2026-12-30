#!/usr/bin/env python3
from pathlib import Path

FILES = {}

FILES["Cargo.toml"] = r'''[package]
name = "mini-ide"
version = "0.1.0"
edition = "2021"

[lib]
name = "mini_ide"
crate-type = ["cdylib", "rlib"]

[dependencies]
eframe = { version = "0.29", default-features = false, features = ["default_fonts", "wgpu", "x11", "android-native-activity"] }
ureq = "2"
serde_json = "1"

[target.'cfg(target_os = "android")'.dependencies]
winit = { version = "0.30", default-features = false, features = ["android-native-activity"] }

[profile.release]
opt-level = "z"
lto = true
codegen-units = 1
strip = "debuginfo"
'''

FILES["src/main.rs"] = r'''fn main() {
    #[cfg(not(target_os = "android"))]
    if let Err(e) = mini_ide::run_desktop() {
        eprintln!("{e}");
    }
}
'''

FILES["src/lib.rs"] = r'''mod ai;
mod app;
mod server;

#[cfg(not(target_os = "android"))]
pub fn run_desktop() -> Result<(), eframe::Error> {
    let dir = std::path::PathBuf::from("projects");
    eframe::run_native(
        "Mini IDE",
        eframe::NativeOptions::default(),
        Box::new(move |cc| Ok(Box::new(app::Ide::new(cc, dir, Box::new(|| {}))))),
    )
}

#[cfg(target_os = "android")]
#[no_mangle]
fn android_main(android: winit::platform::android::activity::AndroidApp) {
    use winit::platform::android::EventLoopBuilderExtAndroid;
    let dir = android
        .internal_data_path()
        .unwrap_or_else(std::env::temp_dir)
        .join("projects");
    let keyboard = android.clone();
    let options = eframe::NativeOptions {
        event_loop_builder: Some(Box::new(move |b| {
            b.with_android_app(android);
        })),
        ..Default::default()
    };
    let result = eframe::run_native(
        "Mini IDE",
        options,
        Box::new(move |cc| {
            let show = Box::new(move || keyboard.show_soft_input(true));
            Ok(Box::new(app::Ide::new(cc, dir, show)))
        }),
    );
    if let Err(e) = result {
        eprintln!("{e}");
    }
}
'''

FILES["src/server.rs"] = r'''use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Component, Path, PathBuf};
use std::time::Duration;

pub fn start(root: PathBuf) -> std::io::Result<u16> {
    let listener = TcpListener::bind("127.0.0.1:0")?;
    let port = listener.local_addr()?.port();
    std::thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let root = root.clone();
            std::thread::spawn(move || {
                if let Err(e) = serve(stream, &root) {
                    eprintln!("http: {e}");
                }
            });
        }
    });
    Ok(port)
}

fn serve(mut stream: TcpStream, root: &Path) -> std::io::Result<()> {
    stream.set_read_timeout(Some(Duration::from_secs(5)))?;
    let mut reader = BufReader::new(stream.try_clone()?);
    let mut first = String::new();
    reader.read_line(&mut first)?;
    let mut line = String::new();
    while reader.read_line(&mut line)? > 2 {
        line.clear();
    }
    let url = first.split_whitespace().nth(1).unwrap_or("/");
    let url = url.split(['?', '#']).next().unwrap_or("/");
    let mut name = url.trim_start_matches('/').replace("%20", " ");
    if name.is_empty() {
        name = "index.html".into();
    }
    let path = Path::new(&name);
    let safe = path.components().all(|c| matches!(c, Component::Normal(_)));
    let body = if safe { std::fs::read(root.join(path)).ok() } else { None };
    let mime = match path.extension().and_then(|e| e.to_str()) {
        Some("html") => "text/html; charset=utf-8",
        Some("css") => "text/css; charset=utf-8",
        Some("js") => "application/javascript; charset=utf-8",
        _ => "application/octet-stream",
    };
    let (status, body) = match body {
        Some(b) => ("200 OK", b),
        None => ("404 Not Found", b"404".to_vec()),
    };
    write!(stream, "HTTP/1.1 {status}\r\nContent-Type: {mime}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n", body.len())?;
    stream.write_all(&body)
}
'''

FILES["src/app.rs"] = r'''use eframe::egui::{self, text::LayoutJob, Color32, FontId, RichText, TextFormat};
use std::io::{BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, Sender};

const BG: Color32 = Color32::from_rgb(0x0F, 0x0F, 0x10);
const PANEL: Color32 = Color32::from_rgb(0x18, 0x18, 0x1B);
const RAISED: Color32 = Color32::from_rgb(0x22, 0x22, 0x26);
const BORDER: Color32 = Color32::from_rgb(0x2A, 0x2A, 0x2E);
const CODE: Color32 = Color32::from_rgb(0xE4, 0xE4, 0xE7);
const MUTED: Color32 = Color32::from_rgb(0x8E, 0x8E, 0x93);

pub struct Ide {
    dir: PathBuf,
    file: String,
    text: String,
    new_name: String,
    menu: bool,
    output: String,
    port: Option<u16>,
    child: Option<Child>,
    tx: Sender<String>,
    rx: Receiver<String>,
    keyboard: Box<dyn Fn()>,
    stdin: Option<ChildStdin>,
    input: String,
    chat: crate::ai::Chat,
    ai_open: bool,
}

fn pipe<R: Read + Send + 'static>(source: R, tx: Sender<String>, ctx: egui::Context) {
    std::thread::spawn(move || {
        for line in BufReader::new(source).lines().map_while(Result::ok) {
            if tx.send(line).is_err() {
                break;
            }
            ctx.request_repaint();
        }
    });
}

fn highlight(text: &str, ext: &str) -> LayoutJob {
    const WORDS: &[&str] = &["def", "class", "import", "from", "return", "if", "else", "elif", "for", "while", "in", "fn", "let", "mut", "pub", "use", "struct", "const", "var", "function", "local", "end", "func", "int", "void"];
    let comment = match ext {
        "py" => "#",
        "lua" => "--",
        _ => "//",
    };
    let mut job = LayoutJob::default();
    let mut i = 0;
    while let Some(c) = text[i..].chars().next() {
        let rest = &text[i..];
        let (len, color) = if rest.starts_with(comment) {
            (rest.find('\n').unwrap_or(rest.len()), MUTED)
        } else if c == '"' || c == '\'' {
            let mut escaped = false;
            let end = rest.char_indices().skip(1).find(|&(_, x)| {
                let hit = x == '\n' || (!escaped && x == c);
                escaped = !escaped && x == '\\';
                hit
            });
            (end.map_or(rest.len(), |(p, _)| p + 1), Color32::from_gray(170))
        } else if c.is_alphanumeric() || c == '_' {
            let n = rest.find(|x: char| !(x.is_alphanumeric() || x == '_')).unwrap_or(rest.len());
            let color = if WORDS.contains(&&rest[..n]) { Color32::WHITE } else { CODE };
            (n, color)
        } else {
            (c.len_utf8(), MUTED)
        };
        job.append(&rest[..len], 0.0, TextFormat::simple(FontId::monospace(14.0), color));
        i += len;
    }
    job
}

impl Ide {
    pub fn new(cc: &eframe::CreationContext<'_>, dir: PathBuf, keyboard: Box<dyn Fn()>) -> Self {
        let mut v = egui::Visuals::dark();
        v.panel_fill = PANEL;
        v.window_fill = PANEL;
        v.extreme_bg_color = BG;
        v.widgets.inactive.weak_bg_fill = RAISED;
        v.widgets.noninteractive.bg_stroke.color = BORDER;
        cc.egui_ctx.set_visuals(v);
        let (tx, rx) = channel();
        let mut ide = Self {
            dir,
            file: "index.html".into(),
            text: "<h1>Привет!</h1>\n".into(),
            new_name: String::new(),
            menu: false,
            output: String::new(),
            port: None,
            child: None,
            tx,
            rx,
            keyboard,
            stdin: None,
            input: String::new(),
            chat: Default::default(),
            ai_open: false,
        };
        if let Err(e) = std::fs::create_dir_all(&ide.dir) {
            ide.output = format!("Ошибка папки: {e}");
        } else if ide.dir.join(&ide.file).exists() {
            ide.open("index.html".into());
        }
        ide
    }

    fn save(&mut self) -> bool {
        match std::fs::write(self.dir.join(&self.file), &self.text) {
            Ok(()) => true,
            Err(e) => {
                self.output = format!("Не сохранено: {e}");
                false
            }
        }
    }

    fn open(&mut self, name: String) {
        match std::fs::read_to_string(self.dir.join(&name)) {
            Ok(t) => {
                self.text = t;
                self.file = name;
            }
            Err(e) => self.output = format!("Не открыт: {e}"),
        }
    }

    fn create(&mut self) {
        let name = self.new_name.trim().to_string();
        if name.is_empty() || name.contains(['/', '\\']) || name.starts_with('.') {
            self.output = "Недопустимое имя файла".into();
        } else if self.dir.join(&name).exists() {
            self.output = "Такой файл уже есть".into();
        } else if self.save() {
            self.file = name;
            self.text.clear();
            self.new_name.clear();
            self.save();
        }
    }

    fn stop(&mut self) {
        if let Some(mut child) = self.child.take() {
            if let Err(e) = child.kill().and_then(|_| child.wait().map(|_| ())) {
                self.output = format!("Не остановлен: {e}");
            }
        }
    }

    fn run(&mut self, ctx: &egui::Context) {
        if !self.save() {
            return;
        }
        self.stop();
        self.output.clear();
        let ext = self.file.rsplit('.').next().unwrap_or("").to_string();
        let program = match ext.as_str() {
            "html" | "css" | "js" => return self.web(ctx, &ext),
            "py" => "python3",
            "lua" => "lua",
            _ => {
                self.output = "Запуск этого типа пока не поддерживается".into();
                return;
            }
        };
        let spawned = Command::new(program)
            .arg(&self.file)
            .current_dir(&self.dir)
            .stdin(Stdio::piped())
            .env("PYTHONUNBUFFERED", "1")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn();
        match spawned {
            Ok(mut child) => {
                if let Some(out) = child.stdout.take() {
                    pipe(out, self.tx.clone(), ctx.clone());
                }
                if let Some(err) = child.stderr.take() {
                    pipe(err, self.tx.clone(), ctx.clone());
                }
                self.stdin = child.stdin.take();
                self.child = Some(child);
            }
            Err(e) => self.output = format!("{program} недоступен: {e}"),
        }
    }

    fn web(&mut self, ctx: &egui::Context, ext: &str) {
        if self.port.is_none() {
            match crate::server::start(self.dir.clone()) {
                Ok(p) => self.port = Some(p),
                Err(e) => self.output = format!("Сервер не запущен: {e}"),
            }
        }
        if let Some(port) = self.port {
            let page = if ext == "html" { self.file.replace(' ', "%20") } else { "index.html".into() };
            let url = format!("http://127.0.0.1:{port}/{page}");
            self.output = url.clone();
            ctx.open_url(egui::OpenUrl::new_tab(url));
        }
    }

    fn insert(&mut self, ctx: &egui::Context, id: egui::Id, s: &str) {
        let Some(mut state) = egui::TextEdit::load_state(ctx, id) else { return };
        let Some(range) = state.cursor.char_range() else { return };
        let at = range.primary.index;
        let byte = self.text.char_indices().nth(at).map_or(self.text.len(), |(b, _)| b);
        self.text.insert_str(byte, s);
        let cursor = egui::text::CCursor::new(at + s.chars().count());
        state.cursor.set_char_range(Some(egui::text::CCursorRange::one(cursor)));
        state.store(ctx, id);
        ctx.memory_mut(|m| m.request_focus(id));
    }

    fn files(&self) -> Vec<String> {
        let Ok(entries) = std::fs::read_dir(&self.dir) else { return Vec::new() };
        let mut names: Vec<String> = entries
            .flatten()
            .filter(|e| e.path().is_file())
            .filter_map(|e| e.file_name().into_string().ok())
            .collect();
        names.sort();
        names
    }
}

impl eframe::App for Ide {
    fn update(&mut self, ctx: &egui::Context, _: &mut eframe::Frame) {
        while let Ok(line) = self.rx.try_recv() {
            self.output.push_str(&line);
            self.output.push('\n');
        }
        if let Some(child) = self.child.as_mut() {
            if matches!(child.try_wait(), Ok(Some(_))) {
                self.child = None;
            } else {
                ctx.request_repaint_after(std::time::Duration::from_millis(200));
            }
        }
        let editor = egui::Id::new("editor");

        egui::TopBottomPanel::top("top").show(ctx, |ui| {
            ui.add_space(28.0);
            ui.horizontal(|ui| {
                if ui.button("Меню").clicked() {
                    self.menu = !self.menu;
                }
                ui.label(RichText::new(&self.file).strong());
                let run = egui::Button::new(RichText::new("▶ Запуск").color(BG)).fill(Color32::WHITE);
                if ui.add(run).clicked() {
                    self.run(ctx);
                }
                if self.child.is_some() && ui.button("■ Стоп").clicked() {
                    self.stop();
                }
                if ui.button("ИИ").clicked() {
                    self.ai_open = !self.ai_open;
                }
                if ui.button("Сохранить").clicked() && self.save() {
                    self.output = "Сохранено".into();
                }
            });
        });

        egui::TopBottomPanel::bottom("bottom").show(ctx, |ui| {
            egui::ScrollArea::horizontal().id_salt("keys").show(ui, |ui| {
                ui.horizontal(|ui| {
                    for key in ["Tab", ":", "(", ")", "[", "]", "{", "}", "=", "\"", "'", ";", "<", ">"] {
                        if ui.button(key).clicked() {
                            let s = if key == "Tab" { "    " } else { key };
                            self.insert(ctx, editor, s);
                        }
                    }
                });
            });
            if self.child.is_some() {
                ui.horizontal(|ui| {
                    ui.add(egui::TextEdit::singleline(&mut self.input).hint_text("stdin"));
                    if ui.button("Ввод").clicked() {
                        if let Some(pipe) = self.stdin.as_mut() {
                            match writeln!(pipe, "{}", self.input) {
                                Ok(()) => self.input.clear(),
                                Err(e) => self.output = format!("stdin: {e}"),
                            }
                        }
                    }
                });
            }
            egui::ScrollArea::vertical().id_salt("out").max_height(100.0).stick_to_bottom(true).show(ui, |ui| {
                ui.monospace(&self.output);
            });
        });

        let width = ctx.screen_rect().width() * 0.42;
        egui::SidePanel::left("menu").exact_width(width).show_animated(ctx, self.menu, |ui| {
            ui.add(egui::TextEdit::singleline(&mut self.new_name).hint_text("main.py"));
            if ui.button("Создать файл").clicked() {
                self.create();
            }
            ui.separator();
            egui::ScrollArea::vertical().show(ui, |ui| {
                for name in self.files() {
                    if ui.selectable_label(name == self.file, &name).clicked() && self.save() {
                        self.open(name);
                    }
                }
            });
        });

        let files = self.files();
        let mut open = self.ai_open;
        let mut apply = None;
        egui::Window::new("ИИ-чат").open(&mut open).default_width(300.0).show(ctx, |ui| {
            apply = self.chat.ui(ui, &self.file, &self.text, &files);
        });
        self.ai_open = open;
        if let Some(code) = apply {
            let backup = self.dir.join(format!("{}.bak", self.file));
            match std::fs::write(backup, &self.text) {
                Ok(()) => {
                    self.text = code;
                    self.save();
                }
                Err(e) => self.output = format!("Нет бэкапа, код не применён: {e}"),
            }
        }

        egui::CentralPanel::default().show(ctx, |ui| {
            let ext = self.file.rsplit('.').next().unwrap_or("").to_string();
            let mut layouter = |ui: &egui::Ui, s: &str, _: f32| ui.fonts(|f| f.layout_job(highlight(s, &ext)));
            egui::ScrollArea::both().show(ui, |ui| {
                ui.horizontal_top(|ui| {
                    let count = self.text.split('\n').count();
                    let numbers: Vec<String> = (1..=count).map(|n| n.to_string()).collect();
                    ui.vertical(|ui| {
                        ui.add_space(2.0);
                        ui.label(RichText::new(numbers.join("\n")).font(FontId::monospace(14.0)).color(MUTED));
                    });
                    let response = ui.add(
                        egui::TextEdit::multiline(&mut self.text)
                            .id(editor)
                            .code_editor()
                            .desired_width(f32::INFINITY)
                            .desired_rows(20)
                            .layouter(&mut layouter),
                    );
                    if response.gained_focus() || response.clicked() {
                        (self.keyboard)();
                    }
                });
            });
        });
    }
}
'''

FILES["android/settings.gradle"] = r'''pluginManagement {
    repositories { google(); mavenCentral(); gradlePluginPortal() }
}
dependencyResolutionManagement {
    repositories { google(); mavenCentral() }
}
include ':app'
'''

FILES["android/build.gradle"] = r'''plugins { id 'com.android.application' version '8.5.2' apply false }
'''

FILES["android/app/build.gradle"] = r'''plugins { id 'com.android.application' }
android {
    namespace 'dev.miniide'
    compileSdk 34
    defaultConfig {
        applicationId 'dev.miniide'
        minSdk 26
        targetSdk 34
        versionCode 1
        versionName '0.1'
    }
    buildTypes { release { signingConfig signingConfigs.debug } }
}
'''

FILES["android/app/src/main/AndroidManifest.xml"] = r'''<manifest xmlns:android="http://schemas.android.com/apk/res/android">
    <uses-permission android:name="android.permission.INTERNET"/>
    <application android:label="Mini IDE" android:hasCode="false" android:usesCleartextTraffic="true">
        <activity android:name="android.app.NativeActivity" android:exported="true"
            android:windowSoftInputMode="adjustResize"
            android:configChanges="orientation|screenSize|screenLayout|keyboardHidden"
            android:theme="@android:style/Theme.DeviceDefault.NoActionBar">
            <meta-data android:name="android.app.lib_name" android:value="mini_ide"/>
            <intent-filter>
                <action android:name="android.intent.action.MAIN"/>
                <category android:name="android.intent.category.LAUNCHER"/>
            </intent-filter>
        </activity>
    </application>
</manifest>
'''

FILES["README.md"] = r'''# Mini IDE

Редактор на Rust/egui: подсветка, файлы, локальный HTTP-сервер для HTML/CSS/JS,
запуск Python и Lua на десктопе (интерпретаторы должны быть установлены).

`cargo run --release`
'''

FILES[".gitignore"] = "target/\nprojects/\nandroid/.gradle/\nandroid/app/build/\nandroid/app/src/main/jniLibs/\n"

FILES["src/ai.rs"] = r'''use eframe::egui;
use std::sync::mpsc::{channel, Receiver};
use std::time::Duration;

#[derive(Default)]
pub struct Chat {
    base: String,
    key: String,
    model: String,
    question: String,
    answer: String,
    asked: String,
    pending: Option<Receiver<Result<String, String>>>,
}

fn ask(base: &str, key: &str, model: &str, prompt: String) -> Result<String, String> {
    let url = format!("{}/chat/completions", base.trim_end_matches('/'));
    let agent = ureq::AgentBuilder::new().timeout(Duration::from_secs(120)).build();
    let mut request = agent.post(&url).set("Content-Type", "application/json");
    if !key.is_empty() {
        request = request.set("Authorization", &format!("Bearer {key}"));
    }
    let body = serde_json::json!({"model": model, "messages": [{"role": "user", "content": prompt}]});
    let response = request.send_string(&body.to_string()).map_err(|e| e.to_string())?;
    let text = response.into_string().map_err(|e| e.to_string())?;
    let json: serde_json::Value = serde_json::from_str(&text).map_err(|e| e.to_string())?;
    json["choices"][0]["message"]["content"]
        .as_str()
        .map(str::to_owned)
        .ok_or_else(|| "В ответе нет текста".to_owned())
}

fn code_block(answer: &str) -> Option<String> {
    let (_, after) = answer.split_once("```")?;
    let (_, body) = after.split_once('\n')?;
    let (code, _) = body.split_once("```")?;
    Some(code.to_owned())
}

impl Chat {
    pub fn ui(&mut self, ui: &mut egui::Ui, file: &str, text: &str, files: &[String]) -> Option<String> {
        if let Some(result) = self.pending.as_ref().and_then(|rx| rx.try_recv().ok()) {
            self.answer = result.unwrap_or_else(|e| format!("Ошибка: {e}"));
            self.pending = None;
        }
        ui.add(egui::TextEdit::singleline(&mut self.base).hint_text("base_url, напр. http://127.0.0.1:8080/v1"));
        ui.add(egui::TextEdit::singleline(&mut self.key).password(true).hint_text("api_key"));
        ui.add(egui::TextEdit::singleline(&mut self.model).hint_text("model"));
        ui.add(egui::TextEdit::multiline(&mut self.question).hint_text("Вопрос"));
        if self.pending.is_some() {
            ui.spinner();
        } else if ui.button("Отправить").clicked() {
            let prompt = format!(
                "Файлы проекта: {}\nОткрыт {file}:\n{text}\n\nЗадача: {}\nЕсли меняешь код, верни весь файл одним блоком.",
                files.join(", "),
                self.question
            );
            let (base, key, model) = (self.base.clone(), self.key.clone(), self.model.clone());
            let (tx, rx) = channel();
            let ctx = ui.ctx().clone();
            std::thread::spawn(move || {
                if tx.send(ask(&base, &key, &model, prompt)).is_ok() {
                    ctx.request_repaint();
                }
            });
            self.asked = file.to_owned();
            self.pending = Some(rx);
        }
        egui::ScrollArea::vertical().max_height(180.0).show(ui, |ui| {
            ui.label(&self.answer);
        });
        let code = code_block(&self.answer).filter(|_| self.asked == file)?;
        ui.button("Применить (с бэкапом)").clicked().then_some(code)
    }
}
'''

for name, body in FILES.items():
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
print(f"Создано файлов: {len(FILES)}")
