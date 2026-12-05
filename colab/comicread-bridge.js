// Runs inside a fresh browser page. Keep the userscript's page and image loaders.
const resources = OPENCOMIC_RESOURCES;
const transport = window[OPENCOMIC_TRANSPORT];
delete window[OPENCOMIC_TRANSPORT];
const version = OPENCOMIC_VERSION;
const values = new Map([['@Languages', 'en'], ['@Version', version]]);
const menu = new Map();
const contexts = [];
const requested = new WeakSet();
const unsafeWindow = window;
let nextMenuId = 0;

const GM = {
	info: {script: {version}},
	getValue: async (key, fallback) => values.has(key) ? values.get(key) : fallback,
	setValue: async (key, value) => { values.set(key, structuredClone(value)); },
	deleteValue: async key => { values.delete(key); },
	listValues: async () => [...values.keys()],
	addValueChangeListener: () => 0,
	removeValueChangeListener: () => {},
	registerMenuCommand: async (label, action) => {
		const id = ++nextMenuId;
		menu.set(id, {label, action});
		return id;
	},
	unregisterMenuCommand: async id => { menu.delete(id); },
};

function GM_getResourceText(name) {
	return resources[name];
}

function GM_addElement(parent, tag, attributes) {
	if(typeof parent === 'string') {
		attributes = tag;
		tag = parent;
		parent = document.head;
	}
	const node = document.createElement(tag);
	for(const [key, value] of Object.entries(attributes)) {
		if(key === 'textContent') node.textContent = value;
		else node.setAttribute(key, value);
	}
	parent.append(node);
	return node;
}

function GM_xmlhttpRequest(details) {
	let aborted = false;
	void (async () => {
		try {
			const {status, statusText, finalUrl, headers, body, mime} = await transport({
				url: new URL(details.url, location.href).href,
				method: details.method || 'GET',
				headers: details.headers || {},
				data: typeof details.data === 'string' ? details.data : null,
				timeout: details.timeout,
			});
			if(aborted) return;
			const bytes = Uint8Array.fromBase64(body);
			const type = details.responseType || 'text';
			const text = ['blob', 'arraybuffer'].includes(type) ? '' : new TextDecoder().decode(bytes);
			let response = text;
			if(type === 'json') response = text ? JSON.parse(text) : null;
			else if(type === 'arraybuffer') response = bytes.buffer;
			else if(type === 'blob') response = new Blob([bytes], {type: mime});
			else if(type === 'document') response = new DOMParser().parseFromString(text, 'text/html');
			details.onprogress?.({loaded: bytes.length, total: bytes.length, lengthComputable: true});
			details.onload?.({response, responseText: text, status, statusText, finalUrl, responseHeaders: headers});
		} catch(error) {
			if(!aborted) details.onerror?.({responseText: String(error.message || error)});
		}
	})();
	return {abort() { aborted = true; }};
}

function collectContext(context) {
	contexts.push(context);
}

let simpleModeStarted = false;
function pageList() {
	if(!contexts.length && !simpleModeStarted) {
		const simpleMode = [...menu.values()].find(item => item.label === 'Enter simple reading mode');
		if(simpleMode) {
			simpleModeStarted = true;
			void simpleMode.action();
		}
	}
	const context = contexts.findLast(item => item.store.manga.show) ||
		contexts.findLast(item => item.canLoadComic());
	if(!context) return null;
	if(!context.store.manga.show && !requested.has(context)) {
		requested.add(context);
		void context.showComic();
	}
	const entry = context.store.imgListMap[context.store.currentImgListId];
	if(!entry?.imgList?.length) return null;
	const images = entry.imgList
		.filter((_, index) => !entry.adList?.has(index))
		.map(image => typeof image === 'string' ? image : image?.src || '');
	if(!images.length || images.some(url => !url)) return null;
	return {title: document.title, images};
}

async function readImage(source) {
	const url = new URL(source, location.href).href;
	const cached = require('components/Manga').store.imgMap[source]?.blobUrl;
	const blob = cached || url.startsWith('data:') || url.startsWith('blob:')
		? await (await fetch(cached || url)).blob()
		: await require('request').downloadImg(url, undefined, 2);
	const encoded = new Uint8Array(await blob.arrayBuffer()).toBase64();
	return encoded;
}
