<?php
/**
 * Plugin Name: TNV — publieke conceptpreview
 * Description: Laat een concept zien zonder WordPress-login, mits de URL een geldige
 *   ondertekening draagt: /?p=<id>&tnv_preview=<verloopt>.<hmac>. De link komt uit
 *   technieuwsvandaag (wordpress_client.public_preview_url) en staat in het nachtrapport.
 *   Het geheim staat in TNV_PREVIEW_SECRET (.env van het project) en hier in
 *   tnv-preview-secret.php (niet in git). Zonder geheim doet deze plugin niets.
 *   Bron: github.com/dgebbink/technieuwsvandaag, wordpress/mu-plugins/.
 */
defined( 'ABSPATH' ) || exit;

function tnv_public_preview_valid( $post_id, $token ) {
	if ( ! defined( 'TNV_PREVIEW_SECRET' ) || '' === TNV_PREVIEW_SECRET ) {
		return false;
	}
	if ( ! preg_match( '/^(\d+)\.([0-9a-f]{32})$/', (string) $token, $m ) ) {
		return false;
	}
	if ( (int) $m[1] < time() ) {
		return false;
	}
	$expected = substr( hash_hmac( 'sha256', $post_id . '|' . $m[1], TNV_PREVIEW_SECRET ), 0, 32 );
	return hash_equals( $expected, $m[2] );
}

function tnv_public_preview_request() {
	static $ok = null;
	if ( null === $ok ) {
		$id = isset( $_GET['p'] ) ? absint( $_GET['p'] ) : 0;
		$ok = $id && isset( $_GET['tnv_preview'] )
			&& tnv_public_preview_valid( $id, wp_unslash( $_GET['tnv_preview'] ) );
	}
	return $ok;
}

add_action( 'pre_get_posts', function ( $query ) {
	if ( is_admin() || ! $query->is_main_query() || ! tnv_public_preview_request() ) {
		return;
	}
	$query->set( 'post_status', array( 'publish', 'draft', 'pending', 'future' ) );
	if ( ! defined( 'DONOTCACHEPAGE' ) ) {
		define( 'DONOTCACHEPAGE', true ); // W3 Total Cache
	}
} );

add_action( 'template_redirect', function () {
	if ( ! tnv_public_preview_request() ) {
		return;
	}
	nocache_headers();
	header( 'X-Robots-Tag: noindex, nofollow', true );
}, 0 );

// Geen canonical-redirect: die zou de ondertekening uit de URL halen.
add_filter( 'redirect_canonical', function ( $redirect ) {
	return tnv_public_preview_request() ? false : $redirect;
} );

add_filter( 'wp_robots', function ( $robots ) {
	if ( tnv_public_preview_request() ) {
		$robots['noindex']  = true;
		$robots['nofollow'] = true;
	}
	return $robots;
} );
