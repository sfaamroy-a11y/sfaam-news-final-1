/* ============================================
   SFAAM NEWS V6 - Global Configuration
   BBC Level News Platform
   ============================================ */
const SFAAM_CONFIG = {
  siteName: 'SFAAM NEWS',
  siteTagline: 'Trusted Journalism. Global Perspective.',
  siteUrl: 'https://sfaamnews.com',
  foundedYear: 2024,
  version: '6.0',
  updateInterval: 'hourly',

  editorialTeam: [
    { name: 'James Mitchell', role: 'Editor-in-Chief', expertise: 'International Affairs', bio: 'Former Reuters correspondent with 15 years covering global politics and diplomacy.' },
    { name: 'Sarah Chen', role: 'Senior Editor', expertise: 'Asia-Pacific', bio: 'Award-winning journalist previously with The Guardian covering Asia.' },
    { name: 'Ahmed Khan', role: 'Regional Editor', expertise: 'South Asia', bio: 'Dawn News veteran specializing in Pakistan-India relations and regional affairs.' },
    { name: 'Emily Watson', role: 'Investigative Editor', expertise: 'US Politics', bio: 'Pulitzer-nominated reporter covering Washington politics and policy.' },
    { name: 'Oliver Brown', role: 'UK Bureau Chief', expertise: 'British Politics', bio: 'Former BBC political correspondent based in London.' }
  ],

  founder: {
    name: 'Shamsulhaq',
    title: 'Founder & CEO, SFAAM NEWS',
    from: 'Bagrot, Gilgit-Baltistan',
    age: 18,
    bio: 'Shamsulhaq is the founder and CEO of SFAAM NEWS, an independent digital news platform built to bring fast, reliable, and accessible journalism to readers around the world.'
  },

  social: {
    facebook: 'https://facebook.com/sfaamnews',
    twitter: 'https://twitter.com/sfaamnews',
    instagram: '#',
    youtube: '#',
    tiktok: '#',
    linkedin: '#',
    whatsapp: 'https://wa.me/923431188853',
    email: 'mailto:editorial@sfaamnews.com',
  },

  contact: {
    editorial: 'editorial@sfaamnews.com',
    tips: 'tips@sfaamnews.com',
    advertising: 'ads@sfaamnews.com',
    phone: '+92 343 1188853',
    address: 'SFAAM Media House, Karachi, Pakistan'
  },

  analytics: { enabled: true, domain: 'sfaamnews.com', src: 'https://plausible.io/js/script.js', gaId: '' },
  images: { logo: 'logo.png', placeholder: 'images/placeholder.jpg' },

  features: {
    darkMode: true,
    pushNotifications: true,
    offlineReading: true,
    readingTime: true,
    bookmarks: true,
    fontSize: true,
    ticker: true,
    aiSummary: true,
    progressBar: true,
    shareButtons: true,
    newsletter: true
  },

  // Region configuration
  regions: {
    world: { label: 'World', flag: '\uD83C\uDF0D', priority: 1 },
    usa: { label: 'USA', flag: '\uD83C\uDDFA\uD83C\uDDF8', priority: 2 },
    uk: { label: 'UK', flag: '\uD83C\uDDEC\uD83C\uDDE7', priority: 3 },
    pakistan: { label: 'Pakistan', flag: '\uD83C\uDDF5\uD83C\uDDF0', priority: 4 },
    india: { label: 'India', flag: '\uD83C\uDDEE\uD83C\uDDF3', priority: 5 }
  }
};

if (typeof module !== 'undefined' && module.exports) module.exports = SFAAM_CONFIG;
