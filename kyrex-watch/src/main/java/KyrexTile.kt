package com.kyrex.watch

import androidx.wear.protolayout.*
import androidx.wear.tiles.RequestBuilders
import androidx.wear.tiles.TileBuilders
import androidx.wear.tiles.TileService
import com.google.common.util.concurrent.Futures

class KyrexTile : TileService() {
    override fun onTileRequest(requestParams: RequestBuilders.TileRequest): com.google.common.util.concurrent.ListenableFuture<TileBuilders.Tile> {
        val activity = ActionBuilders.AndroidActivity.Builder().setPackageName(packageName)
            .setClassName(WatchActivity::class.java.name).build()
        val open = ModifiersBuilders.Clickable.Builder().setId("chat")
            .setOnClick(ActionBuilders.LaunchAction.Builder().setAndroidActivity(activity).build()).build()
        val logo = LayoutElementBuilders.Image.Builder().setResourceId("kyrex_mark")
            .setWidth(DimensionBuilders.dp(60f)).setHeight(DimensionBuilders.dp(60f)).build()
        val caption = LayoutElementBuilders.Text.Builder().setText("Kyrex Chat")
            .setFontStyle(LayoutElementBuilders.FontStyle.Builder().setSize(DimensionBuilders.sp(17f))
                .setColor(ColorBuilders.argb(0xff68e4ff.toInt())).build())
            .build()
        val content = LayoutElementBuilders.Column.Builder()
            .addContent(logo)
            .addContent(LayoutElementBuilders.Spacer.Builder().setHeight(DimensionBuilders.dp(8f)).build())
            .addContent(caption)
            .setModifiers(ModifiersBuilders.Modifiers.Builder().setClickable(open)
                .setPadding(ModifiersBuilders.Padding.Builder().setAll(DimensionBuilders.dp(14f)).build()).build()).build()
        val entry = TimelineBuilders.TimelineEntry.Builder()
            .setLayout(LayoutElementBuilders.Layout.Builder().setRoot(content).build()).build()
        return Futures.immediateFuture(TileBuilders.Tile.Builder().setResourcesVersion("2")
            .setTileTimeline(TimelineBuilders.Timeline.Builder().addTimelineEntry(entry).build()).build())
    }

    override fun onTileResourcesRequest(requestParams: RequestBuilders.ResourcesRequest) =
        Futures.immediateFuture(ResourceBuilders.Resources.Builder().setVersion("2")
            .addIdToImageMapping("kyrex_mark", ResourceBuilders.ImageResource.Builder()
                .setAndroidResourceByResId(ResourceBuilders.AndroidImageResourceByResId.Builder()
                    .setResourceId(R.drawable.kyrex_mark).build()).build()).build())
}
