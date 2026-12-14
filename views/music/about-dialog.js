import { icon } from "./icons.js";

const REPOSITORY_URL = "https://github.com/DustyNora/Astrbot-Plugin-Music-Assistant";
const RELEASES_URL = `${REPOSITORY_URL}/releases`;

function externalLink(label, detail, url, className = "") {
  const link = document.createElement("a");
  link.className = className;
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.setAttribute("aria-label", detail ? `${label}：${detail}` : label);

  const copy = document.createElement("span");
  const title = document.createElement("strong");
  title.textContent = label;
  copy.append(title);
  if (detail) {
    const description = document.createElement("small");
    description.textContent = detail;
    copy.append(description);
  }
  link.append(copy);
  link.insertAdjacentHTML("beforeend", icon("external"));
  return link;
}

function appendSection(body, title, links) {
  const section = document.createElement("section");
  section.className = "about-section";
  const heading = document.createElement("h3");
  heading.textContent = title;
  const list = document.createElement("div");
  list.className = "about-link-list";
  for (const link of links) list.append(link);
  section.append(heading, list);
  body.append(section);
}

export function showAboutDialog({ t, showDialog, closeDialog, version }) {
  const body = document.createElement("div");
  body.className = "about-content";

  const project = document.createElement("header");
  project.className = "about-project";
  const projectIcon = document.createElement("span");
  projectIcon.className = "about-project-icon";
  projectIcon.setAttribute("aria-hidden", "true");
  projectIcon.innerHTML = icon("music");

  const projectCopy = document.createElement("span");
  projectCopy.className = "about-project-copy";
  const nameLine = document.createElement("span");
  nameLine.className = "about-project-name-line";
  const projectName = document.createElement("strong");
  projectName.textContent = "astrbot_plugin_music";
  const versionBadge = document.createElement("span");
  versionBadge.className = "about-version";
  versionBadge.textContent = `${t("aboutVersion", "版本")} ${version || "—"}`;
  nameLine.append(projectName, versionBadge);
  const projectSummary = document.createElement("span");
  projectSummary.textContent = t("aboutSummary", "多平台音乐搜索、播放与歌单管理插件");
  projectCopy.append(nameLine, projectSummary);
  project.append(projectIcon, projectCopy);
  body.append(project);

  appendSection(body, t("projectSection", "项目信息"), [
    externalLink(
      t("aboutRepository", "项目仓库"),
      "DustyNora/Astrbot-Plugin-Music-Assistant",
      REPOSITORY_URL,
    ),
    externalLink(t("aboutRelease", "发行版"), t("aboutReleaseHint", "下载与版本信息"), RELEASES_URL),
    externalLink(t("license", "GNU AGPLv3 许可证"), "AGPL-3.0", "https://www.gnu.org/licenses/agpl-3.0.html"),
  ]);

  const serviceSection = document.createElement("section");
  serviceSection.className = "about-section";
  const serviceHeading = document.createElement("h3");
  serviceHeading.textContent = t("musicServicesSection", "支持的音乐服务");
  const serviceList = document.createElement("div");
  serviceList.className = "about-service-list";
  const services = [
    [t("neteaseMusic", "网易云音乐"), "https://music.163.com/"],
    [t("qqMusic", "QQ 音乐"), "https://y.qq.com/"],
    [t("kugouMusic", "酷狗音乐"), "https://www.kugou.com/"],
    [t("kuwoMusic", "酷我音乐"), "https://www.kuwo.cn/"],
    [t("sodaMusic", "汽水音乐"), "https://music.douyin.com/qishui/"],
    [t("miguMusic", "咪咕音乐"), "https://music.migu.cn/"],
    [t("bilibiliMusic", "哔哩哔哩"), "https://www.bilibili.com/"],
  ];
  for (const [label, url] of services) {
    const link = document.createElement("a");
    link.className = "about-service";
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = label;
    serviceList.append(link);
  }
  serviceSection.append(serviceHeading, serviceList);
  body.append(serviceSection);

  const disclaimer = document.createElement("p");
  disclaimer.className = "about-disclaimer";
  disclaimer.textContent = t("disclaimer");
  body.append(disclaimer);

  showDialog(t("about"), body, [
    { label: t("dismiss"), action: closeDialog },
  ]);
}
