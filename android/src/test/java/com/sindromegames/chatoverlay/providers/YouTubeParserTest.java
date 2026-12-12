package com.sindromegames.chatoverlay.providers;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;

import com.sindromegames.chatoverlay.model.ChatMessage;
import com.sindromegames.chatoverlay.net.JsonTools;

import org.json.JSONArray;
import org.json.JSONObject;
import org.junit.Test;

import java.util.ArrayList;
import java.util.List;

public final class YouTubeParserTest {
    @Test public void reportsAuthorModerationInReplayAndIgnoresInvalidIds() throws Exception {
        List<String> deleted = new ArrayList<>();
        YouTubeProvider provider = new YouTubeProvider(new ProviderCallback() {
            @Override public void onMessage(ChatMessage message) {}
            @Override public void onDelete(String platform, String messageId) {}
            @Override public void onDeleteUser(String platform, String userId) {
                deleted.add(platform + ":" + userId);
            }
            @Override public void onClear(String platform) {}
            @Override public void onStatus(String platform, String status, YouTubeMode mode) {}
        }, "", "", "en");

        provider.parseActions(new JSONArray("""
                [
                    {"markChatItemsByAuthorAsDeletedAction":{"externalChannelId":123}},
                    {"markChatItemsByAuthorAsDeletedAction":{"externalChannelId":" "}},
                    {"replayChatItemAction":{"actions":[
                        {"markChatItemsByAuthorAsDeletedAction":{"externalChannelId":"UC123"}}
                    ]}}
                ]
                """));

        assertEquals(List.of("youtube:UC123"), deleted);
    }

    @Test public void extractsBalancedInitialJson() {
        String html = "before var ytInitialData = {\"nested\":{\"text\":\"} still text\"},"
                + "\"videoId\":\"dQw4w9WgXcQ\"}; after";
        JSONObject object = JsonTools.extractObject(html, "var ytInitialData");
        assertNotNull(object);
        assertEquals("dQw4w9WgXcQ", object.optString("videoId"));
    }

    @Test public void parsesCompatibilityMessageIdentityAndBadges() throws Exception {
        JSONObject item = new JSONObject("{\"liveChatTextMessageRenderer\":{"
                + "\"id\":\"yt-1\",\"authorExternalChannelId\":\"UC123\","
                + "\"authorName\":{\"simpleText\":\"MariaLive\"},"
                + "\"message\":{\"runs\":[{\"text\":\"Olá 😀\"}]},"
                + "\"timestampUsec\":\"1710000000000000\","
                + "\"authorBadges\":[{\"liveChatAuthorBadgeRenderer\":{"
                + "\"tooltip\":\"Owner\"}}]}}}");
        ChatMessage message = YouTubeProvider.compatibilityMessage(item);
        assertNotNull(message);
        assertEquals("MariaLive", message.author);
        assertEquals("UC123", message.authorId);
        assertEquals("Olá 😀", message.text);
        assertEquals(List.of("OWNER"), message.badges);
    }

    @Test public void parsesYouTubeCustomEmojiWithImageAndStableSpan() throws Exception {
        JSONObject item = new JSONObject("{\"liveChatTextMessageRenderer\":{"
                + "\"id\":\"yt-emote\",\"authorName\":{\"simpleText\":\"Maria\"},"
                + "\"message\":{\"runs\":[{\"text\":\"Oi \"},{\"emoji\":{"
                + "\"emojiId\":\"UC-custom-1\",\"shortcuts\":[\":sindrome:\"],"
                + "\"isCustomEmoji\":true,\"image\":{\"thumbnails\":["
                + "{\"url\":\"https://yt3.ggpht.com/small\"},"
                + "{\"url\":\"https://yt3.ggpht.com/large\"}]}}},{\"text\":\"!\"}]}}}");
        ChatMessage message = YouTubeProvider.compatibilityMessage(item);
        assertNotNull(message);
        assertEquals("Oi :sindrome:!", message.text);
        assertEquals(1, message.emotes.size());
        assertEquals(3, message.emotes.get(0).start);
        assertEquals(13, message.emotes.get(0).end);
        assertEquals(":sindrome:", message.emotes.get(0).name);
        assertEquals("https://yt3.ggpht.com/large", message.emotes.get(0).imageUrl);
    }
}
